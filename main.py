import os
import io
import re
import json
import time
import shutil
import asyncio
import sqlite3
import logging
import hashlib
import secrets
import html
import zipfile
import datetime
from urllib.parse import quote, urlencode
from urllib.parse import urlparse
import access_control as AC
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response, JSONResponse, RedirectResponse
from fastapi import File, UploadFile
import base64

from kinopoisk_provider import (provider as kp_provider, usage_status,
                                ADMIN_PASSWORD, ADMIN_SECRET, TMDB_KEY)
import kinopoisk_provider as kpm
from catalog_store import (catalog_search, catalog_upsert, catalog_count, catalog_delete_sync,
                           CATALOG_DB_PATH, coarse_type, catalog_display_type, normalize_title, catalog_cleanup_sync,
                           catalog_get_by_kp, catalog_get_by_field, catalog_get_by_title_norm,
                           catalog_random, catalog_random_filtered, catalog_get_by_items,
                           catalog_rebuild_trigrams, trigram_index_stats,
                           catalog_admin_list_sync, catalog_admin_update_sync,
                           catalog_dashboard_stats_sync)
from catalog_builder import builder as BUILDER

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
_START_TIME = time.time()

DB_PATH = os.getenv('DB_PATH', 'cache.db')


async def _img_cache_cleaner():
    """Раз в сутки удаляет из img_cache файлы старше 7 дней: без этого
    кэш постеров растёт бесконечно (его проверяют на свежесть, но никогда
    не чистят — на популярном сайте это десятки ГБ мёртвых картинок)."""
    IMG_TTL = 7 * 86400
    while True:
        try:
            now = time.time()
            removed = freed = 0
            for name in os.listdir(IMG_CACHE_DIR):
                path = os.path.join(IMG_CACHE_DIR, name)
                try:
                    if os.path.isfile(path) and now - os.path.getmtime(path) > IMG_TTL:
                        freed += os.path.getsize(path)
                        os.remove(path)
                        removed += 1
                except OSError:
                    pass
            if removed:
                logger.info('[img-cache] удалено %d файлов, освобождено %.1f МБ', removed, freed / 1048576)
        except Exception as exc:
            logger.warning('[img-cache] cleaner failed: %s', exc)
        await asyncio.sleep(86400)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info('[access] политика кодов при старте: %s | файл: %s',
                'ВКЛ' if AC.policy_enabled() else 'ВЫКЛ', AC.CODES_FILE)
    asyncio.create_task(_builder_watch())
    asyncio.create_task(_img_cache_cleaner())
    # Сборщик: восстановить сессию из прогресс-файла (очередь ID после
    # лимита/рестарта) и поднять автопродолжение, если оно было включено.
    try:
        BUILDER.boot()
    except Exception as exc:
        logger.warning('[builder] boot: %s', exc)
    try:
        _conn = sqlite3.connect(DB_PATH)
        _conn.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (time.time(),))
        _conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        _conn.commit(); _conn.close()
    except Exception:
        pass
    yield
    global HTTP_CLIENT, TMDB_HTTP_CLIENT
    if HTTP_CLIENT is not None:
        await HTTP_CLIENT.aclose(); HTTP_CLIENT = None
    if TMDB_HTTP_CLIENT is not None:
        await TMDB_HTTP_CLIENT.aclose(); TMDB_HTTP_CLIENT = None
    try:
        await kp_provider.close()
    except Exception:
        pass


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

# ==================== РЕЖИМ ТУННЕЛЯ (GitHub Pages -> API) ====================
# TUNNEL_ON=1  +  TUNNEL_ORIGIN=https://cha3er.github.io
# Cookie работает в кросс-доменном режиме (Pages -> туннель):
# SameSite=None; Secure + CORS для адреса сайта на GitHub Pages.
TUNNEL_ON = os.getenv("TUNNEL_ON", "").lower() in ("1", "true", "yes")
TUNNEL_ORIGIN = os.getenv("TUNNEL_ORIGIN", "https://cha3er.github.io").strip()
COOKIE_SAMESITE = "none" if TUNNEL_ON else "lax"
COOKIE_SECURE = TUNNEL_ON or os.getenv("HTTPS_ON", "").lower() == "true"

if TUNNEL_ON:
    from fastapi.middleware.cors import CORSMiddleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[TUNNEL_ORIGIN, "http://localhost:8000", "http://127.0.0.1:8000",
                      "http://localhost:8001", "http://127.0.0.1:8001"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
        max_age=600,
    )


def _site_redirect(path):
    """В режиме туннеля после Google-входа возвращаем пользователя на фронт
    (GitHub Pages), а не на адрес туннеля/localhost, иначе он увидит другую
    копию сайта. Локально поведение прежнее (относительный редирект)."""
    if TUNNEL_ON:
        return RedirectResponse((TUNNEL_ORIGIN.rstrip('/')) + path)
    return RedirectResponse(path)


from pathlib import Path
from fastapi.staticfiles import StaticFiles

app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

# Путь к админке настраивается через переменную окружения ADMIN_PATH, чтобы
# не держать её на предсказуемом /admin (снижает шум от автосканеров/ботов,
# ищущих типовые панели). Это ДОПОЛНИТЕЛЬНАЯ мера, а не замена входа по
# паролю — основная защита в _require_admin/admin_login ниже по файлу.
ADMIN_PATH = "/" + os.getenv("ADMIN_PATH", "zerkalo-7f3k9x").strip("/")

# ==================== ШЛЮЗ ДОСТУПА ПО КОДАМ ====================
# Всё, кроме служебных путей, требует: валидную сессию + активный привязанный код.
# HTML-страницы отдаём всем (данные всё равно защищены: /api/* остаётся за шлюзом).
# ВАЖНО: '/' здесь НЕ хранится — path.startswith('/') истинно для любого
# пути, и корень в списке полностью отключал шлюз. Корень проверяется
# отдельным точным сравнением в access_gate_middleware.
_GATE_EXEMPT = (
    '/t/', '/film/', '/actor/', '/series/', '/anime', '/anime/', '/uploads/',
    '/catalog', '/random', '/favorites', '/watching', '/planned', '/watched', '/history', '/profile', '/list',
    ADMIN_PATH, '/favicon.ico', '/favicon.svg', '/og-img',
    '/api/access/', '/api/account/register', '/api/account/login', '/api/account/google', '/api/auth/google/',
    '/api/admin/',
)

@app.get("/favicon.svg")
async def favicon_svg():
    from fastapi.responses import FileResponse
    return FileResponse("favicon.svg", media_type="image/svg+xml")

@app.middleware('http')
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    # /api/kp-widget — обёртка плеера трейлера, её задача жить в iframe
    if request.url.path != '/api/kp-widget':
        response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    return response

@app.middleware('http')
async def access_gate_middleware(request: Request, call_next):
    path = request.url.path
    if path == '/' or any(path.startswith(p) for p in _GATE_EXEMPT):
        return await call_next(request)
    if not AC.policy_enabled():
        return await call_next(request)
    user = _account_user(request)
    if user is None:
        # Админская сессия тоже проходит шлюз: иначе при включённой политике
        # кодов из админки не работали бы кнопки, дергающие публичные API
        # (JSON-инспектор, диагностика поиска и т.п.). Кука админа — httponly,
        # отдельная от пользовательской, доступ по ней = владелец сайта.
        admin_status, _admin_msg = _admin_check(request)
        if admin_status is None:
            return await call_next(request)
        return JSONResponse({'detail': 'Требуется вход', 'gate': 'auth'}, status_code=401)
    if AC.check_access(user['username']) != 'ok':
        return JSONResponse({'detail': 'Код доступа отозван. Обратитесь к администратору.', 'gate': 'revoked'},
                            status_code=403)
    return await call_next(request)

# Простая защита от перебора логина/пароля: не более 12 попыток в минуту с одного IP
_AUTH_HITS: dict[str, list[float]] = {}
# Отдельный, более строгий лимит для входа в админку (высокоценная цель —
# компрометация даёт полный доступ к каталогу/ключам/сборщику): не более
# 5 попыток за 5 минут с одного IP. Раньше /api/admin/login вообще не был
# защищён этим middleware — пароль можно было перебирать без ограничений.
_ADMIN_AUTH_HITS: dict[str, list[float]] = {}
ADMIN_LOGIN_WINDOW = 300
ADMIN_LOGIN_MAX_ATTEMPTS = 5

@app.middleware('http')
async def auth_rate_limit_middleware(request: Request, call_next):
    if len(_AUTH_HITS) > 4096:
        _now = time.time()
        for ip in list(_AUTH_HITS):
            _AUTH_HITS[ip] = [t for t in _AUTH_HITS[ip] if _now - t < 60]
            if not _AUTH_HITS[ip]:
                del _AUTH_HITS[ip]
    if request.url.path in ('/api/account/login', '/api/account/register', '/api/account/google', '/api/account/change-password'):
        ip = request.client.host if request.client else '?'
        now = time.time()
        hits = [t for t in _AUTH_HITS.get(ip, []) if now - t < 60]
        hits.append(now)
        _AUTH_HITS[ip] = hits
        if len(hits) > 12:
            return JSONResponse({'detail': 'Слишком много попыток. Подождите минуту.'}, status_code=429)
    if request.url.path == '/api/admin/login':
        ip = request.client.host if request.client else '?'
        now = time.time()
        hits = [t for t in _ADMIN_AUTH_HITS.get(ip, []) if now - t < ADMIN_LOGIN_WINDOW]
        hits.append(now)
        _ADMIN_AUTH_HITS[ip] = hits
        if len(hits) > ADMIN_LOGIN_MAX_ATTEMPTS:
            logging.warning(f"admin login: rate-limit, ip={ip}")
            return JSONResponse({'detail': 'Слишком много попыток входа. Подождите 5 минут.'}, status_code=429)
    return await call_next(request)

# ==================== СЧЁТЧИК ОНЛАЙНА ====================
_ONLINE_TRACK: dict[str, float] = {}
_ONLINE_WINDOW = 300  # 5 минут


@app.middleware('http')
async def online_tracker_middleware(request: Request, call_next):
    path = request.url.path
    # считаем всех, кто обращается к API (кроме админки и служебных)
    if path.startswith('/api/') and not path.startswith('/api/admin'):
        token = request.cookies.get(SESSION_COOKIE)
        ip = request.client.host if request.client else '?'
        key = ('u:' + token[:24]) if token else ('ip:' + ip)
        _ONLINE_TRACK[key] = time.time()
        # чистим при разрастании
        if len(_ONLINE_TRACK) > 2000:
            now = time.time()
            for k in list(_ONLINE_TRACK):
                if now - _ONLINE_TRACK[k] > _ONLINE_WINDOW:
                    del _ONLINE_TRACK[k]
    return await call_next(request)


def _online_count() -> int:
    now = time.time()
    return sum(1 for ts in _ONLINE_TRACK.values() if now - ts <= _ONLINE_WINDOW)

@app.get('/api/access/status')
async def access_status(request: Request):
    """Публичный статус: какую плашку показать."""
    user = _account_user(request)
    if not AC.policy_enabled():
        return {'gate': 'off', 'logged_in': bool(user),
                'username': user['username'] if user else None}
    if not user:
        return {'gate': 'auth'}
    st = AC.check_access(user['username'])
    return {'gate': 'ok' if st == 'ok' else 'revoked', 'logged_in': True,
            'username': user['username']}

kodik_parser = None


def get_kodik_parser():
    global kodik_parser
    if kodik_parser is None:
        try:
            from anime_parsers_ru import KodikParser
            kodik_parser = KodikParser()
        except Exception as exc:
            logger.warning("[Kodik] parser unavailable: %s", exc)
            return None
    return kodik_parser


ANILIBERTY_BASE = "https://aniliberty.top/api/v1"
TMDB_API_KEY = os.getenv("TMDB_API_KEY") or TMDB_KEY
TMDB_PROXY = os.getenv("TMDB_PROXY_URL") or None

TMDB_MOVIE_GENRES = {
    28: "Боевик", 12: "Приключения", 16: "Мультфильм", 35: "Комедия",
    80: "Криминал", 99: "Документальный", 18: "Драма", 10751: "Семейный",
    14: "Фэнтези", 36: "История", 27: "Ужасы", 10402: "Музыка",
    9648: "Детектив", 10749: "Мелодрама", 878: "Фантастика",
    10770: "Телефильм", 53: "Триллер", 10752: "Военный", 37: "Вестерн",
}
TMDB_TV_GENRES = {
    10759: "Боевик и приключения", 16: "Мультфильм", 35: "Комедия",
    80: "Криминал", 99: "Документальный", 18: "Драма", 10751: "Семейный",
    10762: "Детский", 9648: "Детектив", 10763: "Новости",
    10764: "Реалити-шоу", 10765: "Фантастика и фэнтези",
    10766: "Мыльная опера", 10767: "Ток-шоу", 10768: "Война и политика",
    37: "Вестерн",
}

CACHE_TTL_KP = 60 * 60 * 24 * 7
HOME_CACHE_TTL = 60 * 20


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('''CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, timestamp REAL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, salt TEXT NOT NULL, created_at REAL NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS user_state (user_id INTEGER PRIMARY KEY,
        library_json TEXT NOT NULL DEFAULT '{}', history_json TEXT NOT NULL DEFAULT '[]',
        progress_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL, expires_at REAL NOT NULL)''')
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(kp_title_staff)").fetchall()}
        if 'role' not in cols:
            conn.execute("ALTER TABLE kp_title_staff ADD COLUMN role TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(kp_staff)").fetchall()}
        if 'films_synced' not in cols:
            conn.execute("ALTER TABLE kp_staff ADD COLUMN films_synced INTEGER NOT NULL DEFAULT 0")
    except Exception:
        pass
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if 'created_at' not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN created_at REAL")
        if 'ip' not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN ip TEXT")
    except Exception:
        pass
    # Сессии админки — по тому же принципу, что и пользовательские: случайный
    # токен, в БД хранится только его хэш, есть срок годности и возможность
    # отозвать (logout удаляет строку). Раньше кука админки была статичным
    # sha256(ADMIN_SECRET) без привязки к логину — не отзывалась и была
    # предсказуема, если ADMIN_SECRET не задан явно (дефолт был публичной
    # строкой прямо в коде). Так быть не должно.
    conn.execute('''CREATE TABLE IF NOT EXISTS admin_sessions (token_hash TEXT PRIMARY KEY,
        expires_at REAL NOT NULL, created_at REAL NOT NULL, ip TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS admin_audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ip TEXT,
        action TEXT NOT NULL, status INTEGER)''')
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if 'google_sub' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email IS NOT NULL AND email != ''")
        if 'email' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    except Exception:
        pass
    conn.execute('''CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
        username TEXT, title_key TEXT, title_name TEXT, reason TEXT NOT NULL,
        comment TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
        report_ip TEXT DEFAULT '')''')
    conn.execute('''CREATE TABLE IF NOT EXISTS kp_title_details (
        kp_id TEXT PRIMARY KEY,
        facts_json TEXT NOT NULL DEFAULT '{}',
        trailers_json TEXT NOT NULL DEFAULT '[]',
        similars_json TEXT NOT NULL DEFAULT '[]',
        sequels_json TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL
    )''')
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(kp_title_details)").fetchall()}
        if 'incomplete' not in cols:
            conn.execute("ALTER TABLE kp_title_details ADD COLUMN incomplete INTEGER NOT NULL DEFAULT 0")
        if 'retry_at' not in cols:
            conn.execute("ALTER TABLE kp_title_details ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
    except Exception:
        pass
    # Разовая миграция: пометить существующие пустые записи для перезапроса
    try:
        conn.execute("""
            UPDATE kp_title_details 
            SET incomplete=1, retry_at=0 
            WHERE incomplete=0 
              AND (facts_json='{}' OR facts_json IS NULL)
        """)
        conn.execute("""
            UPDATE kp_title_details 
            SET incomplete=1, retry_at=0 
            WHERE incomplete=0 
              AND (trailers_json='[]' OR trailers_json IS NULL)
              AND (similars_json='[]' OR similars_json IS NULL)
              AND NOT EXISTS (
                  SELECT 1 FROM kp_title_staff 
                  WHERE kp_title_staff.kp_id = kp_title_details.kp_id
              )
        """)
        conn.commit()
    except Exception:
        pass
    conn.execute('''CREATE TABLE IF NOT EXISTS kp_staff (
        staff_id TEXT PRIMARY KEY,
        name_ru TEXT, name_en TEXT, poster_url TEXT,
        profession TEXT, birth_date TEXT, death_date TEXT,
        facts_json TEXT DEFAULT '{}',
        updated_at REAL NOT NULL
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS kp_title_staff (
        kp_id TEXT NOT NULL, staff_id TEXT NOT NULL, profession_key TEXT NOT NULL,
        title TEXT, poster TEXT, year TEXT, type TEXT, rating_kp REAL,
        PRIMARY KEY (kp_id, staff_id, profession_key)
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS kp_person_films (
        staff_id TEXT NOT NULL, kp_id TEXT NOT NULL, profession_key TEXT NOT NULL,
        title TEXT, poster TEXT, year TEXT, type TEXT, rating_kp REAL, role TEXT,
        PRIMARY KEY (staff_id, kp_id, profession_key)
    )''')
    try:
        # Разовая миграция v2: фильмография живёт отдельно от составов.
        # Раньше синхронизация людей писала в kp_title_staff — и «один
        # уцелевший актёр» навсегда блокировал пересбор состава тайтла.
        have = conn.execute("SELECT 1 FROM settings WHERE key='person_films_v2'").fetchone()
        if not have:
            conn.execute("""INSERT OR IGNORE INTO kp_person_films
                            (staff_id, kp_id, profession_key, title, poster, year, type, rating_kp, role)
                            SELECT staff_id, kp_id, profession_key, title, poster, year, type, rating_kp, ''
                            FROM kp_title_staff""")
            conn.execute("DELETE FROM kp_title_staff")
            conn.execute("UPDATE kp_staff SET films_synced=0")
            conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('person_films_v2','1')")
            conn.commit()
    except Exception:
        pass
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(user_state)").fetchall()}
        if 'tombstones_json' not in cols:
            conn.execute("ALTER TABLE user_state ADD COLUMN tombstones_json TEXT NOT NULL DEFAULT '{}'")
        if 'revision' not in cols:
            conn.execute("ALTER TABLE user_state ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if 'bio' not in cols:
            conn.execute("ALTER TABLE user_state ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
        if 'banner' not in cols:
            conn.execute("ALTER TABLE user_state ADD COLUMN banner TEXT NOT NULL DEFAULT ''")
        if 'avatar' not in cols:
            conn.execute("ALTER TABLE user_state ADD COLUMN avatar TEXT NOT NULL DEFAULT ''")
    except Exception:
        pass
    conn.commit(); conn.close()


init_db()


def get_cache_kp(key, ttl=None):
    # None = использовать значение из настроек админки (kp_cache_ttl_days)
    if ttl is None:
        ttl = setting('kp_cache_ttl_days') * 86400
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT value, timestamp FROM cache WHERE key = ?", (key,)).fetchone()
        conn.close()
        if row and time.time() - row[1] < ttl:
            return json.loads(row[0])
    except Exception:
        pass
    return None


def set_cache_kp(key, data):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("INSERT OR REPLACE INTO cache (key, value, timestamp) VALUES (?, ?, ?)",
                     (key, json.dumps(data, ensure_ascii=False), time.time()))
        conn.commit(); conn.close()
    except Exception:
        pass


# ==================== АККАУНТЫ ====================
SESSION_COOKIE = "mediaserver_session"
SESSION_TTL = 60 * 60 * 24 * 30


def _password_hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 180_000).hex()


def _session_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _auth_token(request: Request) -> str:
    """Токен сессии: сначала заголовок (Authorization: Bearer / X-Session-Token),
    затем httpOnly-cookie. Заголовок нужен для GitHub Pages -> туннель:
    сторонние cookie в браузерах постепенно отключаются, а адрес quick-туннеля
    меняется при каждом перезапуске (домен cookie теряется)."""
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer ") and auth[7:].strip():
        return auth[7:].strip()
    xtok = (request.headers.get("x-session-token") or "").strip()
    if xtok:
        return xtok
    return request.cookies.get(SESSION_COOKIE) or ""


def _account_user(request: Request):
    token = _auth_token(request)
    if not token:
        return None
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute(
            "SELECT u.id, u.username, u.email, u.google_sub, s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
            (_session_hash(token),)).fetchone()
        if not row:
            conn.close(); return None
        if row[4] < time.time():
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (_session_hash(token),))
            conn.commit(); conn.close(); return None
        conn.close()
        return {"id": int(row[0]), "username": row[1], "email": row[2] or "", "has_google": bool(row[3])}
    except Exception:
        return None


def _create_session(user_id: int, ip: str = ''):
    token = secrets.token_urlsafe(48)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO sessions(token_hash,user_id,expires_at,created_at,ip) VALUES(?,?,?,?,?)",
                 (_session_hash(token), user_id, time.time() + SESSION_TTL, time.time(), str(ip)[:64]))
    conn.commit(); conn.close()
    return token


def _auth_response(user, token):
    response = JSONResponse({"user": {"id": user["id"], "username": user["username"]}, "token": token})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite=COOKIE_SAMESITE, secure=COOKIE_SECURE, path="/")
    return response


@app.post("/api/account/register")
async def account_register(request: Request, payload: dict):
    username = str(payload.get("username", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))
    code = str(payload.get("code", "")).strip()
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')
    if not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_\-]{3,32}", username):
        AC.record_login(username, ip, ua, False, 'bad_username')
        raise HTTPException(400, "Логин: 3–32 символа, буквы/цифры/_/-")
    if email and (len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}", email)):
        AC.record_login(username, ip, ua, False, 'bad_email')
        raise HTTPException(400, "Некорректный email")
    if len(password) < 8 or not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"\d", password):
        raise HTTPException(400, "Пароль: минимум 8 символов, заглавная и строчная буквы, цифра")
        AC.record_login(username, ip, ua, False, 'weak_password')
        raise HTTPException(400, "Пароль: минимум 8 символов, буквы и цифры")
    ok_code, why = AC.validate_for_register(code)
    if not ok_code:
        AC.record_login(username, ip, ua, False, f'register:{why}')
        raise HTTPException(403, why)
    salt = secrets.token_bytes(16)
    conn = sqlite3.connect(DB_PATH)
    if email and conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone():
        conn.close()
        AC.record_login(username, ip, ua, False, 'email_taken')
        raise HTTPException(409, "Этот email уже используется — возможно, ты входил через Google")
    try:
        cur = conn.execute("INSERT INTO users(username,password_hash,salt,created_at,email) VALUES(?,?,?,?,?)",
                           (username, _password_hash(password, salt), salt.hex(), time.time(), email or None))
        user_id = cur.lastrowid
        conn.execute("INSERT INTO user_state(user_id,library_json,history_json,progress_json,tombstones_json,"
                     "updated_at,revision) VALUES(?,?,?,?,?,?,0)", (user_id, '{}', '[]', '{}', '{}', time.time()))
        conn.commit(); conn.close()
    except sqlite3.IntegrityError:
        conn.close()
        AC.record_login(username, ip, ua, False, 'name_taken')
        raise HTTPException(409, "Такой логин или email уже заняты")
    if AC.policy_enabled():
        if not AC.bind_code(code, username):
            conn = sqlite3.connect(DB_PATH)
            conn.execute("DELETE FROM user_state WHERE user_id=?", (user_id,))
            conn.execute("DELETE FROM users WHERE id=?", (user_id,))
            conn.commit(); conn.close()
            AC.record_login(username, ip, ua, False, 'code_taken_race')
            raise HTTPException(403, "Код уже использован")
    AC.record_login(username, ip, ua, True, 'registered')
    user = {"id": int(user_id), "username": username}
    return _auth_response(user, _create_session(user["id"], ip))


@app.post("/api/account/login")
async def account_login(request: Request, payload: dict):
    login = str(payload.get("login") or payload.get("username") or "").strip()
    password = str(payload.get("password", ""))
    code = str(payload.get("code", "")).strip()
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')
    if not login:
        raise HTTPException(400, "Укажи email или логин")
    conn = sqlite3.connect(DB_PATH)
    if '@' in login:
        row = conn.execute("SELECT id,username,password_hash,salt,is_banned,google_sub FROM users WHERE email=?",
                           (login.lower(),)).fetchone()
    else:
        row = conn.execute("SELECT id,username,password_hash,salt,is_banned,google_sub FROM users WHERE username=?",
                           (login,)).fetchone()
    conn.close()
    if row and int(row[4] or 0):
        AC.record_login(login, ip, ua, False, 'banned')
        raise HTTPException(403, "Аккаунт заблокирован администратором")
    if not row or not secrets.compare_digest(_password_hash(password, bytes.fromhex(row[3])), row[2]):
        if row and row[5]:
            AC.record_login(login, ip, ua, False, 'google_account_password')
            raise HTTPException(401, "Этот email привязан к аккаунту Google — войди через кнопку «Войти через Google»")
        AC.record_login(login, ip, ua, False, 'bad_credentials')
        raise HTTPException(401, "Неверный email/логин или пароль")
    ok_code, why = AC.validate_for_login(row[1], code)
    if not ok_code:
        AC.record_login(row[1], ip, ua, False, f'login:{why}')
        raise HTTPException(403, why)
    AC.record_login(row[1], ip, ua, True, 'login')
    user = {"id": int(row[0]), "username": row[1]}
    return _auth_response(user, _create_session(user["id"], ip))


@app.post("/api/account/logout")
async def account_logout(request: Request):
    token = _auth_token(request)
    if token:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_session_hash(token),))
        conn.commit(); conn.close()
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response

# ==================== ВХОД ЧЕРЕЗ GOOGLE ====================
_GOOGLE_CFG_CACHE = {'ts': 0.0, 'client_id': '', 'client_secret': ''}


class _NeedCode(Exception):
    def __init__(self, why: str):
        self.why = why


def _google_cfg() -> dict:
    """client_id/client_secret: api_keys.json (секция google) или переменные окружения."""
    now = time.time()
    if now - _GOOGLE_CFG_CACHE['ts'] < 15:
        return dict(_GOOGLE_CFG_CACHE)
    _GOOGLE_CFG_CACHE['ts'] = now
    cfg = {'client_id': '', 'client_secret': ''}
    try:
        with open(kpm.KEYS_FILE, encoding='utf-8') as f:
            g = json.load(f).get('google') or {}
        cfg['client_id'] = str(g.get('client_id') or '').strip()
        cfg['client_secret'] = str(g.get('client_secret') or '').strip()
    except Exception:
        pass
    env_id = os.getenv('GOOGLE_CLIENT_ID', '').strip()
    env_sec = os.getenv('GOOGLE_CLIENT_SECRET', '').strip()
    if env_id:
        cfg['client_id'] = env_id
    if env_sec:
        cfg['client_secret'] = env_sec
    _GOOGLE_CFG_CACHE.update(cfg)
    return dict(_GOOGLE_CFG_CACHE)


def _google_client_id() -> str:
    return _google_cfg().get('client_id', '')


_TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ъ': '',
    'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
}


def _translit(s: str) -> str:
    return ''.join(_TRANSLIT.get(ch, ch) for ch in (s or '').lower())


def _username_from_profile(name: str, email: str) -> str:
    """Логин из имени Google-аккаунта (с транслитерацией),
    запасной вариант — префикс почты. Занятые имена нумеруются."""
    base = ''
    for candidate in [name or '', (name or '').split(' ')[0] if name else '']:
        cand = _translit(candidate).replace(' ', '_')
        cand = re.sub(r'[^a-z0-9_\-]', '', cand)[:24].strip('_-')
        if len(cand) >= 3:
            base = cand
            break
    if not base:
        base = re.sub(r'[^A-Za-z0-9_\-]', '', (email.split('@')[0] or ''))[:24]
    if len(base) < 3:
        base = 'user' + secrets.token_hex(2)
    conn = sqlite3.connect(DB_PATH)
    uname, n = base, 0
    while conn.execute("SELECT 1 FROM users WHERE username=?", (uname,)).fetchone():
        n += 1
        uname = f"{base[:28]}{n}"
    conn.close()
    return uname


def _google_base_url(request: Request) -> str:
    """Внешний адрес сайта, каким его видит браузер: туннель/домен -> https, localhost -> http."""
    host = request.headers.get('host') or request.url.netloc
    if host.startswith('localhost') or host.startswith('127.'):
        return 'http://' + host
    proto = request.headers.get('x-forwarded-proto') or 'https'
    return f'{proto}://{host}'


def _google_redirect_uri(request: Request) -> str:
    """Единый redirect_uri для всех OAuth-потоков Google.

    В туннель-режиме (фронт на GitHub Pages) адрес туннеля меняется при каждом
    запуске, поэтому в Google Console его не зарегистрировать. Используем
    стабильный адрес сайта: https://cha3er.github.io/api/auth/google/callback —
    GitHub Pages отдаёт на этом пути наш 404.html, код которого пересылает
    параметры колбэка бэкенду или в opener (popup)."""
    if TUNNEL_ON:
        return TUNNEL_ORIGIN.rstrip('/') + '/api/auth/google/callback'
    return _google_base_url(request) + '/api/auth/google/callback'


def _google_token_info_local(id_token: str) -> dict:
    """Быстрая локальная проверка id_token — БЕЗ поездки в tokeninfo Google
    (экономит 0.5-2с на каждый popup-вход). Токен мы получили сами через
    обмен кода с client_secret по TLS, поэтому проверяем локально:
    aud == наш client_id, срок годности, email подтверждён."""
    try:
        import base64
        payload_b64 = id_token.split('.')[1]
        payload_b64 += '=' * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:
        raise HTTPException(401, "Не удалось прочитать токен Google")
    if claims.get("aud") != _google_client_id():
        raise HTTPException(401, "Токен выдан для другого сайта")
    if float(claims.get("exp") or 0) < time.time():
        raise HTTPException(401, "Токен Google истёк")
    if str(claims.get("email_verified", "")).lower() not in ("true", "1"):
        raise HTTPException(401, "У аккаунта Google не подтверждён email")
    if not claims.get("sub") or "@" not in str(claims.get("email") or ""):
        raise HTTPException(400, "В токене нет email")
    return claims


async def _google_token_info(id_token: str) -> dict:
    """Проверка id_token у Google: aud == наш client_id, email подтверждён."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token})
    except Exception as exc:
        logger.warning("[google] tokeninfo: %s", exc)
        raise HTTPException(502, "Google не ответил, попробуй ещё раз")
    if r.status_code != 200:
        raise HTTPException(401, "Токен Google неверный или истёк")
    info = r.json()
    if info.get("aud") != _google_client_id():
        raise HTTPException(401, "Токен выдан для другого сайта")
    if str(info.get("email_verified", "")).lower() not in ("true", "1"):
        raise HTTPException(401, "У аккаунта Google не подтверждён email")
    if not info.get("sub") or "@" not in str(info.get("email") or ""):
        raise HTTPException(400, "В токене нет email")
    return info


def _google_login_user(info: dict, code: str, ip: str, ua: str):
    """По проверенному токену находит/создаёт пользователя. Возвращает (user, created_new)."""
    sub = str(info.get("sub") or "").strip()
    email = str(info.get("email") or "").strip().lower()
    conn = sqlite3.connect(DB_PATH)
    created_new = False
    try:
        row = conn.execute("SELECT id, username, is_banned FROM users WHERE google_sub=?", (sub,)).fetchone()
        if row:
            if int(row[2] or 0):
                AC.record_login(row[1], ip, ua, False, 'banned')
                raise HTTPException(403, "Аккаунт заблокирован администратором")
            username = row[1]
            ok_code, why = AC.validate_for_login(username, code)
            if not ok_code:
                AC.record_login(username, ip, ua, False, f'google:{why}')
                raise HTTPException(403, why)
            user = {"id": int(row[0]), "username": username}
        else:
            if AC.policy_enabled():
                ok_code, why = AC.validate_for_register(code)
                if not ok_code:
                    AC.record_login(email, ip, ua, False, f'google_reg:{why}')
                    raise _NeedCode(why)
            username = _username_from_profile(str(info.get("name") or ""), email)
            salt = secrets.token_bytes(16)
            phash = _password_hash(secrets.token_urlsafe(24), salt)
            try:
                cur = conn.execute(
                    "INSERT INTO users(username,password_hash,salt,created_at,google_sub,email) VALUES(?,?,?,?,?,?)",
                    (username, phash, salt.hex(), time.time(), sub, email))
                conn.execute("INSERT INTO user_state(user_id,library_json,history_json,progress_json,"
                             "tombstones_json,updated_at,revision) VALUES(?,?,?,?,?,?,0)",
                             (cur.lastrowid, '{}', '[]', '{}', '{}', time.time()))
                conn.commit()
            except sqlite3.IntegrityError:
                conn.rollback()
                raise HTTPException(409, "Аккаунт уже создан, попробуй ещё раз")
            if AC.policy_enabled() and not AC.bind_code(code, username):
                conn.execute("DELETE FROM user_state WHERE user_id=?", (cur.lastrowid,))
                conn.execute("DELETE FROM users WHERE id=?", (cur.lastrowid,))
                conn.commit()
                AC.record_login(username, ip, ua, False, 'google_code_taken_race')
                raise HTTPException(403, "Код уже использован")
            user = {"id": int(cur.lastrowid), "username": username}
            created_new = True
        picture = str(info.get("picture") or "").strip()
        if picture:
            st = conn.execute("SELECT avatar FROM user_state WHERE user_id=?", (user["id"],)).fetchone()
            if st and not (st[0] or "").strip():
                conn.execute("UPDATE user_state SET avatar=?, revision=revision+1, updated_at=? WHERE user_id=?",
                             (picture[:500], time.time(), user["id"]))
                conn.commit()
    finally:
        conn.close()
    AC.record_login(user["username"], ip, ua, True, 'google')
    return user, created_new


@app.get("/api/auth/google/config")
async def google_config():
    cfg = _google_cfg()
    return {"enabled": bool(cfg.get('client_id')), "client_id": cfg.get('client_id', ''),
            "redirect": bool(cfg.get('client_id') and cfg.get('client_secret'))}


@app.post("/api/account/google")
async def account_google(request: Request, payload: dict):
    """Вход через кнопку GIS: браузер присылает id_token."""
    if not _google_client_id():
        raise HTTPException(400, "Вход через Google не настроен")
    credential = str(payload.get("credential") or "").strip()
    code = str(payload.get("code") or "").strip()
    if not credential:
        raise HTTPException(400, "Пустой токен Google")
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')
    info = await _google_token_info(credential)
    try:
        user, created_new = _google_login_user(info, code, ip, ua)
    except _NeedCode as exc:
        return JSONResponse({"detail": exc.why, "need_code": True}, status_code=403)
    token = _create_session(user["id"], ip)
    response = JSONResponse({"user": user, "new": created_new, "token": token})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite=COOKIE_SAMESITE,
                        secure=COOKIE_SECURE, path="/")
    return response


@app.post("/api/account/google/oauth")
async def account_google_oauth(request: Request, payload: dict):
    """Popup-вход через Google: обмен authorization_code на id_token.

    Код приходит из окна accounts.google.com с redirect_uri = сайт на Pages
    (https://cha3er.github.io/api/auth/google/callback) — он стабилен и
    зарегистрирован в Google Console, в отличие от адреса quick-туннеля.
    Дальше фронт использует обычный /api/account/google с этим id_token
    (общая логика входа/регистрации/кода доступа). link=1 — привязка Google
    к уже вошедшему аккаунту (кнопка в настройках)."""
    cfg = _google_cfg()
    if not cfg.get('client_id') or not cfg.get('client_secret'):
        raise HTTPException(400, "Вход через Google не настроен")
    code = str(payload.get("code") or "").strip()
    link = str(payload.get("link") or "") in ("1", "true", "yes")
    if not code:
        raise HTTPException(400, "Пустой код Google")
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post("https://oauth2.googleapis.com/token", data={
                "code": code,
                "client_id": cfg.get('client_id', ''),
                "client_secret": cfg.get('client_secret', ''),
                "redirect_uri": _google_redirect_uri(request),
                "grant_type": "authorization_code"})
    except Exception as exc:
        logger.warning("[google] oauth exchange: %s", exc)
        raise HTTPException(502, "Google не ответил, попробуй ещё раз")
    if r.status_code != 200:
        logger.warning("[google] oauth exchange HTTP %s: %s", r.status_code, r.text[:300])
        raise HTTPException(401, "Google не принял код — попробуй войти заново")
    id_token = str(r.json().get("id_token") or "")
    if not id_token:
        raise HTTPException(401, "Google не вернул токен")
    info = _google_token_info_local(id_token)

    if link:
        # --- привязка Google к текущей сессии (как в /api/auth/google/callback) ---
        me = _account_user(request)
        if me is None:
            raise HTTPException(401, "Сессия истекла — войди и повтори привязку")
        if me.get('has_google'):
            raise HTTPException(400, "Google уже привязан к аккаунту")
        gsub = str(info.get("sub") or "").strip()
        gemail = str(info.get("email") or "").strip().lower()
        conn = sqlite3.connect(DB_PATH)
        if conn.execute("SELECT id FROM users WHERE google_sub=?", (gsub,)).fetchone():
            conn.close()
            raise HTTPException(400, "Этот Google уже привязан к другому аккаунту — "
                                     "похоже, это твой старый Google-профиль. Удали его и повтори")
        conn.execute("UPDATE users SET google_sub=?, email=COALESCE(NULLIF(email,''), ?) WHERE id=?",
                     (gsub, gemail, me["id"]))
        conn.commit()
        conn.close()
        ip = request.client.host if request.client else ''
        ua = request.headers.get('user-agent', '')
        AC.record_login(me["username"], ip, ua, True, 'google_link')
        return {"ok": True, "linked": me["username"]}

    # --- обычный вход/регистрация: делаем всё сразу (один запрос ---
    # --- от браузера, без повторной поездки в /api/account/google) ---
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')
    access_code = str(payload.get("access") or "").strip()
    try:
        user, created_new = _google_login_user(info, access_code, ip, ua)
    except _NeedCode as exc:
        # нужен код доступа: отдаём id_token, чтобы фронт мог повторить вход
        # через обычный /api/account/google после ввода кода
        return JSONResponse({"detail": exc.why, "need_code": True, "id_token": id_token}, status_code=403)
    token = _create_session(user["id"], ip)
    response = JSONResponse({"user": user, "new": created_new, "token": token})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite=COOKIE_SAMESITE,
                        secure=COOKIE_SECURE, path="/")
    return response


def _is_private_ip(host: str) -> bool:
    parts = (host or '').split('.')
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return False
    a, b = int(parts[0]), int(parts[1])
    return a in (10, 26, 0) or (a == 192 and b == 168) \
        or (a == 172 and 16 <= b <= 31) or (a == 169 and b == 254)


@app.get("/api/auth/google/start")
async def google_start(request: Request, link: int = Query(0)):
    """Редирект на страницу выбора аккаунта Google.
    link=1 — привязка Google к уже вошедшему аккаунту (кнопка в настройках)."""
    cfg = _google_cfg()
    if not cfg.get('client_id'):
        raise HTTPException(400, "Вход через Google не настроен")
    host = (request.headers.get('host') or request.url.netloc).split(':')[0]
    if _is_private_ip(host):
        return _site_redirect('/?gerr=' + quote(
            'Вход через Google не работает на локальном адресе (IP) — используй логин/пароль или публичную ссылку сайта'))
    state = secrets.token_urlsafe(16)
    auth_url = ("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": cfg['client_id'],
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }))
    response = RedirectResponse(auth_url)
    response.set_cookie("g_state", state, max_age=600, httponly=True, samesite="lax", path="/")
    if link:
        response.set_cookie("g_link", "1", max_age=600, httponly=True, samesite="lax", path="/")
    return response


@app.get("/api/auth/google/callback")
async def google_callback(request: Request, code: str = Query(''), state: str = Query('')):
    ip = request.client.host if request.client else ''
    ua = request.headers.get('user-agent', '')

    def back(err):
        return _site_redirect('/?gerr=' + quote(str(err)))

    if not code:
        return back('вход отменён')
    saved = request.cookies.get('g_state') or ''
    if not saved or not state or not secrets.compare_digest(saved, state):
        return back('просроченная попытка — попробуй ещё раз')
    cfg = _google_cfg()
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post("https://oauth2.googleapis.com/token", data={
                "code": code,
                "client_id": cfg.get('client_id', ''),
                "client_secret": cfg.get('client_secret', ''),
                "redirect_uri": _google_redirect_uri(request),
                "grant_type": "authorization_code"})
    except Exception as exc:
        logger.warning("[google] token exchange: %s", exc)
        return back('Google не ответил, попробуй ещё раз')
    if r.status_code != 200:
        logger.warning("[google] token exchange HTTP %s: %s", r.status_code, r.text[:300])
        return back('Google не принял код')
    id_token = str(r.json().get("id_token") or "")
    if not id_token:
        return back('Google не вернул токен')
    try:
        info = await _google_token_info(id_token)
    except HTTPException as exc:
        return back(exc.detail)

    # --- ПРИВЯЗКА Google к уже вошедшему аккаунту (кнопка в настройках) ---
    if request.cookies.get('g_link'):
        me = _account_user(request)
        if me is None:
            resp = _site_redirect('/settings?gerr=' + quote('Сессия истекла — войди и повтори привязку'))
        elif me.get('has_google'):
            resp = _site_redirect('/settings?gerr=' + quote('Google уже привязан к аккаунту'))
        else:
            gsub = str(info.get("sub") or "").strip()
            gemail = str(info.get("email") or "").strip().lower()
            conn = sqlite3.connect(DB_PATH)
            if conn.execute("SELECT id FROM users WHERE google_sub=?", (gsub,)).fetchone():
                conn.close()
                resp = _site_redirect('/settings?gerr=' + quote(
                    'Этот Google уже привязан к другому аккаунту — похоже, это твой старый Google-профиль. Удали его и повтори'))
            else:
                conn.execute("UPDATE users SET google_sub=?, email=COALESCE(NULLIF(email,''), ?) WHERE id=?",
                             (gsub, gemail, me['id']))
                conn.commit()
                conn.close()
                resp = _site_redirect('/settings?glinked=1')
        resp.delete_cookie('g_link', path='/')
        return resp

    # --- обычный вход / регистрация через Google ---
    try:
        user, created_new = _google_login_user(info, "", ip, ua)
    except _NeedCode as exc:
        return back(exc.why)
    except HTTPException as exc:
        return back(exc.detail)
    token = _create_session(user["id"], ip)
    response = _site_redirect('/?gok=' + quote(user["username"]) + ('&gnew=1' if created_new else ''))
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite=COOKIE_SAMESITE,
                        secure=COOKIE_SECURE, path="/")
    response.delete_cookie("g_state", path="/")
    return response


@app.get("/api/account/me")
async def account_me(request: Request):
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    # Отдаём токен сессии: фронт сохраняет его в localStorage и дальше шлёт
    # Authorization: Bearer — сессия не зависит от домена (cookie нужен только
    # для same-origin и старых клиентов). Так вход переживает смену адреса
    # quick-туннеля и GitHub Pages.
    return {"user": user, "token": _auth_token(request)}


def _item_identity(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    if item.get("kinopoiskId"):
        return f"kp:{item.get('kinopoiskId')}"
    if item.get("tmdbId"):
        return f"tmdb:{item.get('tmdbId')}:{item.get('type','')}"
    if item.get("imdbId"):
        return f"imdb:{item.get('imdbId')}"
    return f"title:{normalize_title(item.get('title',''))}:{item.get('year','')}:{item.get('type','')}"

def _item_identity_keys(item) -> set[str]:
    """ВСЕ идентичности записи (для склейки дублей истории): сильные
    внешние id (без типа у tmdb — кино и тв делят номера) + основной
    ключ + название+год+категория. Две записи — один тайтл, если их
    множества пересекаются."""
    if not isinstance(item, dict):
        return set()
    keys: set[str] = set()
    if item.get("kinopoiskId"):
        keys.add(f"kp:{item.get('kinopoiskId')}")
    if item.get("imdbId"):
        keys.add(f"imdb:{item.get('imdbId')}")
    if item.get("tmdbId"):
        keys.add(f"tmdb:{item.get('tmdbId')}")
    primary = _item_identity(item)
    if primary:
        keys.add(primary)
    tn = normalize_title(item.get('title', ''))
    if tn:
        # coarse-вариант названия: тип у источников разный («Фильм»/«movie»),
        # а категория — одна; без этого дубль не склеился бы
        keys.add(f"title:{tn}:{_year_value(item.get('year')) or ''}:{coarse_type(item)}")
    return keys


def _normalize_history(history):
    """История без дублей: один тайтл — одна запись (самая свежая — она
    же самая полная, записывается уже с проставленными id). Раньше склейка
    шла по ОДНОМУ ключу: тайтл, открытый как tmdb-карточка, а потом
    получивший kinopoiskId, оставался в истории двумя карточками."""
    entries, seen = [], set()
    for item in sorted(history or [], key=lambda x: float(x.get('historyUpdatedAt', 0) or 0), reverse=True):
        if not isinstance(item, dict):
            continue
        keys = _item_identity_keys(item)
        if not keys or (keys & seen):
            continue
        seen |= keys
        entries.append(item)
    return entries[:100]

def _load_user_state(conn, user_id):
    row = conn.execute("SELECT library_json,history_json,progress_json,revision,bio,banner,avatar "
                       "FROM user_state WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        conn.execute("INSERT INTO user_state(user_id,library_json,history_json,progress_json,tombstones_json,"
                     "updated_at,revision) VALUES(?,?,?,?,?,?,0)", (user_id, '{}', '[]', '{}', '{}', time.time()))
        return {}, [], {}, 0, '', '', ''
    return (json.loads(row[0] or '{}'), json.loads(row[1] or '[]'), json.loads(row[2] or '{}'),
            int(row[3] or 0), row[4] or '', row[5] or '', row[6] or '')


def _save_user_state(conn, user_id, library, history, progress, revision, bio=None, banner=None, avatar=None):
    sets = ["library_json=?", "history_json=?", "progress_json=?", "updated_at=?", "revision=?"]
    params = [json.dumps(library, ensure_ascii=False), json.dumps(history, ensure_ascii=False),
              json.dumps(progress, ensure_ascii=False), time.time(), revision]
    if bio is not None:
        sets.append("bio=?"); params.append(str(bio)[:500])
    if banner is not None:
        sets.append("banner=?"); params.append(str(banner)[:500])
    if avatar is not None:
        sets.append("avatar=?"); params.append(str(avatar)[:500])
    conn.execute(f"UPDATE user_state SET {', '.join(sets)} WHERE user_id=?", (*params, user_id))


def _state_payload(user, library, history, progress, revision, bio='', banner='', avatar=''):
    return {"user": user, "library": library, "history": history, "progress": progress,
            "revision": revision, "bio": bio, "banner": banner, "avatar": avatar}


def _history_key(item):
    return _item_identity(item)


def _apply_library_action(library, action, key, item, value, now):
    library = {k: (dict(v) if isinstance(v, dict) else {}) for k, v in (library or {}).items()}
    for bucket in ('favorites', 'watching', 'planned', 'watched', 'dropped', 'onhold', 'ratings'):
        library.setdefault(bucket, {})
    if action == 'set_favorite':
        if bool(value):
            library['favorites'][key] = {'item': item, 'updatedAt': now}
        else:
            library['favorites'].pop(key, None)
    elif action == 'set_rating':
            rating = float(value) if value else 0
            if rating > 5:
                rating = min(5.0, round((rating / 10) * 5 * 2) / 2)
            if 0.5 <= rating <= 5:
                library['ratings'][key] = {'item': item, 'rating': rating, 'updatedAt': now}
            else:
                library['ratings'].pop(key, None)
    elif action == 'set_watch_status':
        status = value if value in ('watching', 'planned', 'watched', 'dropped', 'onhold') else None
        for bucket in ('watching', 'planned', 'watched', 'dropped', 'onhold'):
            library[bucket].pop(key, None)
        if status:
            library[status][key] = {'item': item, 'updatedAt': now}
    return library


@app.get("/api/account/state")
async def account_state(request: Request, since: int = Query(0)):
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    library, history, progress, revision, bio, banner, avatar = _load_user_state(conn, user['id'])
    conn.close()
    if int(since or 0) == revision:
        return Response(status_code=304)
    return _state_payload(user, library, history, progress, revision, bio, banner, avatar)


@app.post("/api/account/action")
async def account_action(request: Request, payload: dict):
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    action = str(payload.get('action', '')).strip()
    item = payload.get('item') if isinstance(payload.get('item'), dict) else {}
    key = str(payload.get('key') or _item_identity(item)).strip()
    if not key:
        raise HTTPException(400, "Не указан идентификатор тайтла")
    now = time.time() * 1000
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute('BEGIN IMMEDIATE')
    try:
        library, history, progress, revision, bio, banner, avatar = _load_user_state(conn, user['id'])
        if action in ('set_favorite', 'set_watch_status', 'set_rating'):
            library = _apply_library_action(library, action, key, item, payload.get('value'), now)
        elif action == 'history_add':
            h = dict(item); h['historyUpdatedAt'] = now
            existing = {_history_key(x): x for x in history if isinstance(x, dict) and _history_key(x)}
            existing[key] = h
            history = _normalize_history(existing.values())
        elif action == 'history_remove':
            keys = _item_identity_keys(item)
            if key:
                keys.add(key)
            history = [x for x in history if not (_item_identity_keys(x) & keys)]
        elif action == 'progress_set':
            value = payload.get('value') if isinstance(payload.get('value'), dict) else {}
            value = dict(value); value['updatedAt'] = now
            old = dict(progress.get(key) or {})
            if old.get('runtime') and not value.get('runtime'):
                value['runtime'] = old['runtime']   # хронометраж переживает обновление позиции
            progress = dict(progress); progress[key] = value
        elif action == 'progress_remove':
            progress = dict(progress); progress.pop(key, None)
        elif action == 'set_runtime':
            # хронометраж тайтла (минуты) — едет в том же progress-словаре,
            # что и позиция просмотра: синхронизируется между устройствами
            value = payload.get('value') if isinstance(payload.get('value'), dict) else {}
            minutes = int(value.get('runtime') or 0)
            row = dict(progress.get(key) or {})
            if minutes > 0:
                row['runtime'] = minutes
                row['updatedAt'] = now
                progress = dict(progress); progress[key] = row
            elif row:
                row.pop('runtime', None)
                progress = dict(progress); progress[key] = row
        else:
            raise HTTPException(400, "Неизвестное действие")
        revision += 1
        _save_user_state(conn, user['id'], library, history, progress, revision)
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    return _state_payload(user, library, history, progress, revision, bio, banner, avatar)


@app.post("/api/account/bootstrap")
async def account_bootstrap(request: Request, payload: dict):
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    local_lib = payload.get('library') if isinstance(payload.get('library'), dict) else {}
    local_hist = payload.get('history') if isinstance(payload.get('history'), list) else []
    local_prog = payload.get('progress') if isinstance(payload.get('progress'), dict) else {}
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000'); conn.execute('BEGIN IMMEDIATE')
    try:
        library, history, progress, revision, bio, banner, avatar = _load_user_state(conn, user['id'])
        for bucket in ('favorites', 'watching', 'planned', 'watched', 'dropped', 'onhold', 'ratings'):
            library.setdefault(bucket, {})
            for k, v in (local_lib.get(bucket, {}) or {}).items():
                if k not in library[bucket]:
                    library[bucket][k] = v
        for k in set(library['watching']) | set(library['planned']) | set(library['watched']) \
                | set(library['dropped']) | set(library['onhold']):
            candidates = [(float(library[b][k].get('updatedAt', 0) or 0), b)
                          for b in ('watching', 'planned', 'watched', 'dropped', 'onhold') if k in library[b]]
            if candidates:
                winner = max(candidates)[1]
                for b in ('watching', 'planned', 'watched', 'dropped', 'onhold'):
                    if b != winner:
                        library[b].pop(k, None)
        by_key = {_history_key(x): x for x in history if isinstance(x, dict) and _history_key(x)}
        for x in local_hist:
            k = _history_key(x)
            if k and (k not in by_key or float(x.get('historyUpdatedAt', 0) or 0) >= float(by_key[k].get('historyUpdatedAt', 0) or 0)):
                by_key[k] = x
        history = _normalize_history(by_key.values())
        for k, v in (local_prog or {}).items():
            row = dict(progress.get(k) or {})
            rt = int(v.get('runtime') or 0)
            if rt > 0 and not row.get('runtime'):
                row['runtime'] = rt              # хронометраж подтягиваем всегда, не только по свежести
            if not row or float(v.get('updatedAt', 0) or 0) >= float(row.get('updatedAt', 0) or 0):
                merged_row = dict(v)
                if row.get('runtime') and not merged_row.get('runtime'):
                    merged_row['runtime'] = row['runtime']
                progress[k] = merged_row
            elif row:
                progress[k] = row
        revision += 1
        _save_user_state(conn, user['id'], library, history, progress, revision)                                   
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    return _state_payload(user, library, history, progress, revision, bio, banner, avatar)

@app.post("/api/account/profile")
async def account_update_profile(request: Request, payload: dict):
    """Профиль: bio/баннер/аватар + смена никнейма (страница настроек)."""
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    username = str(payload.get("username") or "").strip()
    bio = str(payload.get("bio") or "")[:500]
    banner = str(payload.get("banner") or "")[:500]
    avatar = str(payload.get("avatar") or "")[:500]
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute('BEGIN IMMEDIATE')
    try:
        if username and username != user["username"]:
            if not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_\-]{3,32}", username):
                raise HTTPException(400, "Никнейм: 3–32 символа, буквы/цифры/_/-")
            if conn.execute("SELECT id FROM users WHERE username=? AND id<>?", (username, user["id"])).fetchone():
                raise HTTPException(409, "Такой никнейм уже занят")
            conn.execute("UPDATE users SET username=? WHERE id=?", (username, user["id"]))
        # сохраняем, какие файлы удаляем с диска (пустое поле = картинку сняли)
        _old = _load_user_state(conn, user['id'])
        removed = []
        if _old[5] and _old[5] != banner:
            removed.append(_old[5])
        if _old[6] and _old[6] != avatar:
            removed.append(_old[6])
        library, history, progress, revision, _, _, _ = _old
        revision += 1
        _save_user_state(conn, user['id'], library, history, progress, revision, bio, banner, avatar)
        conn.commit()
        for url in removed:
            _delete_user_image(url)
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    fresh = _account_user(request) or user
    return _state_payload(fresh, library, history, progress, revision, bio, banner, avatar)

@app.post("/api/account/change-password")
async def account_change_password(request: Request, payload: dict):
    """Смена пароля (настройки). Все прочие сессии выкидываются, текущая живёт."""
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    current = str(payload.get("current") or "")
    new = str(payload.get("new") or "")
    if len(new) < 8 or not re.search(r"[A-Z]", new) or not re.search(r"[a-z]", new) or not re.search(r"\d", new):
        raise HTTPException(400, "Пароль: минимум 8 символов, заглавная и строчная буквы, цифра")
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT password_hash, salt FROM users WHERE id=?", (user["id"],)).fetchone()
    if not row or not secrets.compare_digest(_password_hash(current, bytes.fromhex(row[1])), row[0]):
        conn.close()
        raise HTTPException(401, "Неверный текущий пароль")
    salt = secrets.token_bytes(16)
    conn.execute("UPDATE users SET password_hash=?, salt=? WHERE id=?",
                 (_password_hash(new, salt), salt.hex(), user["id"]))
    token = request.cookies.get(SESSION_COOKIE) or ''
    conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user["id"], _session_hash(token)))
    conn.commit(); conn.close()
    return {"ok": True}


@app.post("/api/account/logout-all")
async def account_logout_all(request: Request):
    """Выйти со всех устройств, кроме текущего."""
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    token = request.cookies.get(SESSION_COOKIE) or ''
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user["id"], _session_hash(token)))
    conn.commit(); conn.close()
    return {"ok": True, "ended": max(0, cur.rowcount)}



UPLOAD_DIR = os.getenv('UPLOAD_DIR', 'uploads')
ALLOWED_IMAGE_TYPES = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 МБ

# Целевые размеры ресайза пользовательских картинок (экономия ~95%):
# аватар нигде не показывается крупнее ~64px, баннер — ~1600px.
IMG_RESIZE = {
    'avatar': (256, 256),     # WebP ~15–40 КБ вместо фото на 3 МБ
    'banner': (1600, 450),    # WebP ~80–200 КБ
}


def _resize_user_image(content: bytes, kind: str) -> bytes | None:
    """Сжимает аватар/баннер до нужного размера в WebP. GIF теряет
    анимацию — для аватара это приемлемо; при любой ошибке возвращаем
    None, и тогда файл сохранится как есть (проверенный путь не ломается)."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        im = Image.open(io.BytesIO(content))
        im = ImageOps.exif_transpose(im)          # учитываем EXIF-поворот телефона
        if im.mode not in ('RGB', 'RGBA'):
            im = im.convert('RGBA' if 'A' in im.mode else 'RGB')
        max_w, max_h = IMG_RESIZE.get(kind, (1600, 1600))
        im.thumbnail((max_w, max_h), Image.LANCZOS)
        if im.mode != 'RGBA':
            im = im.convert('RGB')
        buf = io.BytesIO()
        im.save(buf, 'WEBP', quality=82, method=4)
        out = buf.getvalue()
        return out if 0 < len(out) < len(content) or kind else None
    except Exception as exc:
        logger.warning("[upload] resize failed (%s): %s — сохраняю оригинал", kind, exc)
        return None


def _delete_user_image(url: str | None) -> None:
    """Удаляет старый файл с диска при замене/удалении картинки.
    В url приходит '/uploads/avatars/1_1738400000.webp' — проверяем
    маску имени, чтобы случайно не снести чужой файл."""
    if not url or not url.startswith('/uploads/'):
        return
    try:
        parts = url.split('/')
        folder, fname = parts[-2], parts[-1]
        if folder not in ('avatars', 'banners'):
            return
        # имя всегда: <user_id>_<timestamp>.<ext> — строга маска от path traversal
        if not re.fullmatch(r"\d+_\d+\.\w{3,5}", fname):
            return
        path = os.path.join(UPLOAD_DIR, folder, fname)
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(os.path.join(UPLOAD_DIR, 'avatars'), exist_ok=True)
os.makedirs(os.path.join(UPLOAD_DIR, 'banners'), exist_ok=True)


@app.post("/api/account/upload")
async def account_upload_image(request: Request, file: UploadFile = File(...)):
    """Загрузка аватара или баннера профиля. Файл сохраняется на сервере,
    возвращается URL для использования в профиле."""
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(400, "Только JPG, PNG, WebP или GIF")
    content = await file.read()
    if len(content) > MAX_IMAGE_SIZE:
        raise HTTPException(400, "Файл больше 5 МБ")
    ext = ALLOWED_IMAGE_TYPES[file.content_type]
    # определяем папку по имени файла (avatar_... или banner_...)
    folder = 'banners' if (file.filename or '').startswith('banner') else 'avatars'
    kind = 'banner' if folder == 'banners' else 'avatar'
    # старую картинку этой же роли снесём после успешной записи новой
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        row = conn.execute(f"SELECT {kind} FROM user_state WHERE user_id=?", (user['id'],)).fetchone()
        old_url = row[0] if row else None
    finally:
        conn.close()
    # ресайз до рабочего размера (WebP): аватар ~30 КБ, баннер ~150 КБ
    resized = _resize_user_image(content, kind)
    if resized:
        content = resized
        ext = '.webp'
    fname = f"{user['id']}_{int(time.time())}{ext}"
    fpath = os.path.join(UPLOAD_DIR, folder, fname)
    with open(fpath, 'wb') as f:
        f.write(content)
    _delete_user_image(old_url)   # старый файл больше не нужен
    url = f"/uploads/{folder}/{fname}"
    # сразу пишем в user_state
    field = 'banner' if folder == 'banners' else 'avatar'
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    try:
        conn.execute(f"UPDATE user_state SET {field}=?, revision=revision+1 WHERE user_id=?",
                     (url, user['id']))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "url": url}


@app.get("/uploads/{folder}/{filename}")
async def serve_upload(folder: str, filename: str):
    """Отдача загруженных файлов (аватары, баннеры)."""
    if folder not in ('avatars', 'banners'):
        raise HTTPException(404, "Not found")
    if not re.fullmatch(r"[\w\-.]+", filename):
        raise HTTPException(404, "Not found")
    fpath = os.path.join(UPLOAD_DIR, folder, filename)
    if not os.path.isfile(fpath):
        raise HTTPException(404, "Not found")
    from fastapi.responses import FileResponse
    return FileResponse(fpath)

@app.delete("/api/account")
async def account_delete(request: Request):
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Не авторизован")
    conn = sqlite3.connect(DB_PATH)
    state = conn.execute("SELECT avatar, banner FROM user_state WHERE user_id=?", (user['id'],)).fetchone()
    conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
    conn.execute("DELETE FROM user_state WHERE user_id=?", (user["id"],))
    conn.execute("DELETE FROM users WHERE id=?", (user["id"],))
    conn.commit(); conn.close()
    # файлы профиля умирают вместе с аккаунтом
    if state:
        _delete_user_image(state[0])
        _delete_user_image(state[1])
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ==================== СТРАНИЦЫ + OG-ПРЕВЬЮ ====================
def is_smart_tv(request: Request) -> bool:
    ua = request.headers.get("user-agent", "").lower()
    tv_keywords = ["smart-tv", "smarttv", "googletv", "hbbtv", "povtv", "netcast", "viera",
                   "appletv", "roku", "dlna", "vizio", "sony bravia", "philips", "sharp",
                   "webos", "tizen", "opera tv", "pov-tv", "vidaa", "lge browser", "lg browser",
                   "samsung smart", "panasonic", "toshiba", "hisense", "haier",
                   "tv safari", "tv_browser", "smartbrowser"]
    return any(kw in ua for kw in tv_keywords)


# SPA отдаётся как файл, читаем один раз и кэшируем в памяти
_SPA_CACHE: dict[str, str] = {}


def _spa_text(request: Request) -> str:
    page = "index_tv.html" if is_smart_tv(request) else "index.html"
    text = _SPA_CACHE.get(page)
    if text is None:
        try:
            with open(page, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            with open("index.html", "r", encoding="utf-8") as f:
                text = f.read()
        _SPA_CACHE[page] = text
    return text


def _inject_head(html_text: str, block: str) -> str:
    if "</head>" not in html_text:
        return html_text
    return html_text.replace("</head>", block + "</head>", 1)


_SITE_OG = (
    '<meta property="og:title" content="MediaServer — тёмный кинозал">\n'
    '<meta property="og:description" content="Фильмы, сериалы и аниме в одном месте.">\n'
    '<meta property="og:type" content="website">\n'
    '<meta property="og:site_name" content="MediaServer">'
)


async def _og_lookup(key: str):
    """Локальный поиск записи каталога для OG-превью — БЕЗ внешних API:
    краулеры соцсетей не будут ждать запросов к Кинопоиску (и не сожгут
    квоту). Нет записи — отдаём обычный SPA без тегов."""
    scheme, _, tail = (key or '').partition(':')
    ident = tail.split(':', 1)[0].strip()
    if not ident:
        return None
    try:
        if scheme == 'kp' and ident.isdigit():
            return await asyncio.to_thread(catalog_get_by_kp, ident)
        if scheme == 'tmdb':
            return await asyncio.to_thread(catalog_get_by_field, 'tmdb_id', ident)
        if scheme == 'imdb':
            return await asyncio.to_thread(catalog_get_by_field, 'imdb_id', ident)
        if scheme == 'kodik':
            return await asyncio.to_thread(catalog_get_by_field, 'kodik_id', ident)
        if scheme == 'anilibria':
            return await asyncio.to_thread(catalog_get_by_field, 'anilibria_id', ident)
        if scheme == 'title':
            return await asyncio.to_thread(catalog_get_by_title_norm, normalize_title(ident))
    except Exception:
        return None
    return None


def _og_html(rec: dict, request: Request) -> str:
    title = str(rec.get('title') or '').strip() or 'MediaServer'
    year = str(rec.get('year') or '').strip()
    kind = str(rec.get('type') or '').strip()
    full = f"{title} ({year})" if year else title
    if kind and len(full) < 90:
        full = f"{full} · {kind}"
    desc = ' '.join(str(rec.get('description') or '').split())[:300]
    poster = str(rec.get('poster') or '')
    tags = [
        f'<meta property="og:title" content="{html.escape(full)}">',
        '<meta property="og:type" content="video.movie">',
        '<meta property="og:site_name" content="MediaServer">',
    ]
    if desc:
        tags.append(f'<meta property="og:description" content="{html.escape(desc)}">')
    if poster.startswith('http'):
        try:
            base = str(request.base_url).rstrip('/')
            img_url = f"{base}/og-img?url={quote(poster)}"
            tags.append(f'<meta property="og:image" content="{img_url}">')
            tags.append('<meta name="twitter:card" content="summary_large_image">')
            tags.append(f'<meta name="twitter:image" content="{img_url}">')
        except Exception:
            pass
    return "\n".join(tags)


@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    return HTMLResponse(_inject_head(_spa_text(request), _SITE_OG))


@app.get("/t/{key:path}", response_class=HTMLResponse)
async def title_page_t(request: Request, key: str):
    html_text = _spa_text(request)
    rec = await _og_lookup(key)
    if rec:
        html_text = _inject_head(html_text, _og_html(rec, request))
    return HTMLResponse(html_text)


@app.get("/film/{ident}", response_class=HTMLResponse)
@app.get("/series/{ident}", response_class=HTMLResponse)
@app.get("/anime/{ident}", response_class=HTMLResponse)
@app.get("/film/{ident}/", response_class=HTMLResponse)
@app.get("/series/{ident}/", response_class=HTMLResponse)
@app.get("/anime/{ident}/", response_class=HTMLResponse)
async def title_page_kind(request: Request, ident: str):
    html_text = _spa_text(request)
    if ident.isdigit():
        rec = await _og_lookup('kp:' + ident)
        if rec:
            html_text = _inject_head(html_text, _og_html(rec, request))
    return HTMLResponse(html_text)


@app.get("/actor/{ident}", response_class=HTMLResponse)
@app.get("/actor/{ident}/", response_class=HTMLResponse)
def actor_page(request: Request, ident: str):
    return HTMLResponse(_spa_text(request))

# ==================== SPA-СТРАНИЦЫ РАЗДЕЛОВ ====================
# Те же SPA, что и корень: фронт сам разберёт путь (/catalog, /favorites,
# /watching, /planned, /watched, /history, /random) и покажет нужный раздел.
# Без этих роутов F5 или прямая ссылка на раздел отдавали бы 404.
@app.get("/list", response_class=HTMLResponse)
@app.get("/catalog", response_class=HTMLResponse)
@app.get("/random", response_class=HTMLResponse)
@app.get("/favorites", response_class=HTMLResponse)
@app.get("/watching", response_class=HTMLResponse)
@app.get("/planned", response_class=HTMLResponse)
@app.get("/watched", response_class=HTMLResponse)
@app.get("/history", response_class=HTMLResponse)
@app.get("/anime", response_class=HTMLResponse)
@app.get("/profile", response_class=HTMLResponse)
@app.get("/settings", response_class=HTMLResponse)
def spa_section_page(request: Request):
    return HTMLResponse(_inject_head(_spa_text(request), _SITE_OG))

# ==================== УПРАВЛЕНИЕ ДОСТУПОМ ПО КОДАМ ====================
@app.post("/api/admin/access/policy")
async def admin_access_policy(request: Request, payload: dict):
    _require_admin(request)
    AC.set_policy(bool(payload.get('enabled')))
    return {"ok": True, "enabled": AC.policy_enabled()}


@app.get("/api/admin/access/data")
async def admin_access_data(request: Request):
    _require_admin(request)
    return {"enabled": AC.policy_enabled(), "codes": AC.list_codes(),
            "users": AC.list_users(), "logins": AC.recent_logins()}


@app.post("/api/admin/access/add_code")
async def admin_access_add_code(request: Request, payload: dict):
    _require_admin(request)
    try:
        entry = AC.add_code(str(payload.get('label', '')), payload.get('code') or None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "plaintext": entry.pop('plaintext'), **{k: v for k, v in entry.items()}}


@app.post("/api/admin/access/code_toggle")
async def admin_access_code_toggle(request: Request, payload: dict):
    _require_admin(request)
    if not AC.set_code_active(str(payload.get('hash')), bool(payload.get('active'))):
        raise HTTPException(404, "Код не найден")
    return {"ok": True}


@app.post("/api/admin/access/code_delete")
async def admin_access_code_delete(request: Request, payload: dict):
    _require_admin(request)
    if not AC.delete_code(str(payload.get('hash'))):
        raise HTTPException(404, "Код не найден")
    return {"ok": True}


@app.post("/api/admin/access/user_new_code/{username}")
async def admin_access_user_new_code(request: Request, username: str):
    _require_admin(request)
    entry = AC.issue_new_code_for_user(username)
    if entry is None:
        raise HTTPException(404, "Пользователь не найден или уже имеет коды")
    return {"ok": True, "plaintext": entry.pop('plaintext')}


@app.post("/api/admin/access/user_reset_password/{username}")
async def admin_access_user_reset_password(request: Request, payload: dict, username: str):
    _require_admin(request)
    password = str(payload.get('password', ''))
    if len(password) < 6:
        raise HTTPException(400, "Пароль минимум 6 символов")
    salt = secrets.token_bytes(16)
    if not AC.reset_password(username, password, salt.hex(), _password_hash(password, salt)):
        raise HTTPException(404, "Пользователь не найден")
    return {"ok": True}

# ==================== УПРАВЛЕНИЕ ПОЛЬЗОВАТЕЛЯМИ И СЕССИЯМИ (АДМИН) ====================

def _user_id(username: str) -> int | None:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
    conn.close()
    return int(row[0]) if row else None


@app.post("/api/admin/users/{username}/logout-all")
async def admin_user_logout_all(request: Request, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    conn.commit(); conn.close()
    return {"ok": True, "ended": max(0, cur.rowcount)}


@app.post("/api/admin/users/{username}/ban")
async def admin_user_ban(request: Request, payload: dict, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    reason = str(payload.get('reason') or '').strip()[:200]
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET is_banned=1, ban_reason=? WHERE id=?", (reason, uid))
    # бан сразу выкидывает сессии — иначе активная жила бы до истечения TTL
    conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    conn.commit(); conn.close()
    return {"ok": True}


@app.post("/api/admin/users/{username}/unban")
async def admin_user_unban(request: Request, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET is_banned=0, ban_reason='' WHERE id=?", (uid,))
    conn.commit(); conn.close()
    return {"ok": True}


@app.delete("/api/admin/users/{username}")
async def admin_user_delete(request: Request, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    conn.execute("DELETE FROM user_state WHERE user_id=?", (uid,))
    conn.execute("DELETE FROM access_logins WHERE username=?", (username,))
    conn.execute("DELETE FROM users WHERE id=?", (uid,))
    conn.commit(); conn.close()
    freed = AC.unbind_user_codes(username)
    return {"ok": True, "freed_codes": freed}


@app.get("/api/admin/users/{username}/export")
async def admin_user_export(request: Request, username: str):
    _require_admin(request)
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT id,username,created_at,last_login,last_ip,last_ua,is_banned,ban_reason "
                       "FROM users WHERE username=?", (username,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(404, "Пользователь не найден")
    state = conn.execute("SELECT library_json,history_json,progress_json FROM user_state WHERE user_id=?",
                         (row[0],)).fetchone()
    logins = conn.execute("SELECT ts,ip,ua,ok,reason FROM access_logins WHERE username=? "
                          "ORDER BY ts DESC LIMIT 200", (username,)).fetchall()
    conn.close()

    def jload(s, default):
        try:
            return json.loads(s or default)
        except Exception:
            return json.loads(default)

    data = {
        "user": {"id": row[0], "username": row[1], "created_at": row[2], "last_login": row[3],
                 "last_ip": row[4], "last_ua": row[5], "is_banned": bool(row[6]), "ban_reason": row[7]},
        "library": jload(state[0], '{}') if state else {},
        "history": jload(state[1], '[]') if state else [],
        "progress": jload(state[2], '{}') if state else {},
        "recent_logins": [{"ts": l[0], "ip": l[1], "ua": l[2], "ok": bool(l[3]), "reason": l[4]} for l in logins],
        "exported_at": time.time(),
    }
    fname = "user_" + re.sub(r'[^A-Za-z0-9_-]', '_', username) + ".json"
    return Response(content=json.dumps(data, ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.post("/api/admin/users/{username}/clear-history")
async def admin_user_clear_history(request: Request, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute("UPDATE user_state SET history_json='[]', revision=revision+1, updated_at=? WHERE user_id=?",
                 (time.time(), uid))
    conn.commit(); conn.close()
    return {"ok": True}


@app.post("/api/admin/users/{username}/clear-library")
async def admin_user_clear_library(request: Request, username: str):
    _require_admin(request)
    uid = _user_id(username)
    if uid is None:
        raise HTTPException(404, "Пользователь не найден")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute("UPDATE user_state SET library_json='{}', progress_json='{}', revision=revision+1, "
                 "updated_at=? WHERE user_id=?", (time.time(), uid))
    conn.commit(); conn.close()
    return {"ok": True}


@app.get("/api/admin/sessions")
async def admin_sessions(request: Request):
    _require_admin(request)
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""SELECT s.token_hash, u.username, s.expires_at, s.created_at, s.ip
                           FROM sessions s JOIN users u ON u.id=s.user_id
                           ORDER BY s.expires_at DESC LIMIT 500""").fetchall()
    arows = conn.execute("SELECT token_hash, expires_at, created_at, ip FROM admin_sessions "
                         "ORDER BY expires_at DESC LIMIT 100").fetchall()
    conn.close()
    now = time.time()
    return {
        "user_sessions": [{"hash": r[0], "username": r[1], "expires_at": r[2],
                           "created_at": r[3], "ip": r[4] or '', "expired": float(r[2] or 0) < now}
                          for r in rows],
        "admin_sessions": [{"hash": r[0], "expires_at": r[1], "created_at": r[2],
                            "ip": r[3] or '', "expired": float(r[1] or 0) < now} for r in arows],
    }


@app.delete("/api/admin/sessions/{token_hash}")
async def admin_session_delete(request: Request, token_hash: str):
    _require_admin(request)
    # это SHA-256-хэш (не сам токен) — безопасно передавать в URL
    if not re.fullmatch(r"[0-9a-f]{64}", token_hash or ''):
        raise HTTPException(400, "Некорректный hash сессии")
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
    if cur.rowcount == 0:
        cur = conn.execute("DELETE FROM admin_sessions WHERE token_hash=?", (token_hash,))
    conn.commit(); conn.close()
    if cur.rowcount == 0:
        raise HTTPException(404, "Сессия не найдена")
    return {"ok": True}

# ==================== ЖАЛОБЫ НА ТАЙТЛЫ ====================
REPORT_REASONS = {
    'player': 'Плеер не работает / нет видео',
    'wrong_title': 'Открылся не тот тайтл',
    'wrong_data': 'Неверные данные (постер, год, описание)',
    'audio': 'Проблема со звуком / озвучкой',
    'other': 'Другое',
}


@app.post("/api/report")
async def submit_report(request: Request, payload: dict):
    """Жалоба на тайтл от пользователя. Требует входа (анти-спам), антифлуд
    10/час, дедуп: повторная жалоба на тот же тайтл не создаёт новую запись."""
    user = _account_user(request)
    if not user:
        raise HTTPException(401, "Войди в аккаунт, чтобы отправить жалобу")
    reason = str(payload.get('reason') or '').strip()
    if reason not in REPORT_REASONS:
        raise HTTPException(400, "Неизвестная причина")
    item = payload.get('item') if isinstance(payload.get('item'), dict) else {}
    title_name = str(item.get('title') or payload.get('title') or '').strip()[:200]
    title_key = str(payload.get('key') or _item_identity(item)).strip()[:120]
    if not title_key:
        raise HTTPException(400, "Не указан тайтл")
    comment = str(payload.get('comment') or '').strip()[:500]
    ip = request.client.host if request.client else ''
    conn = sqlite3.connect(DB_PATH)
    try:
        recent = conn.execute("SELECT COUNT(*) FROM reports WHERE username=? AND ts > ?",
                              (user['username'], time.time() - 3600)).fetchone()[0]
        if recent >= 10:
            raise HTTPException(429, "Слишком много жалоб за последний час")
        dup = conn.execute("SELECT id FROM reports WHERE username=? AND title_key=? AND status='open'",
                           (user['username'], title_key)).fetchone()
        if dup:
            return {"ok": True, "dedup": True}
        conn.execute("INSERT INTO reports(ts,username,title_key,title_name,reason,comment,report_ip) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (time.time(), user['username'], title_key, title_name, reason, comment, str(ip)[:64]))
        conn.commit()
    finally:
        conn.close()
    msg = f"🚩 Жалоба: «{title_name}»\nПричина: {REPORT_REASONS.get(reason, reason)}\nОт: {user['username']}"
    if comment:
        msg += f"\nКомментарий: {comment[:200]}"
    _notify(msg)
    return {"ok": True}

@app.post("/api/admin/reports/bulk")
async def admin_reports_bulk(request: Request, payload: dict):
    """Массовые действия: отклонить все открытые / удалить по статусу."""
    _require_admin(request)
    action = str(payload.get('action') or '')
    conn = sqlite3.connect(DB_PATH)
    try:
        if action == 'resolve':
            new_status = 'fixed' if str(payload.get('to') or 'fixed') == 'fixed' else 'dismissed'
            cur = conn.execute("UPDATE reports SET status=? WHERE status='open'", (new_status,))
            conn.commit()
            return {"ok": True, "affected": cur.rowcount}
        if action == 'delete':
            status = str(payload.get('status') or 'open')
            status = status if status in ('open', 'fixed', 'dismissed') else 'open'
            cur = conn.execute("DELETE FROM reports WHERE status=?", (status,))
            conn.commit()
            return {"ok": True, "affected": cur.rowcount}
        raise HTTPException(400, "Неизвестное действие")
    finally:
        conn.close()

@app.get("/api/admin/reports")
async def admin_reports(request: Request, status: str = Query('open')):
    _require_admin(request)
    status = status if status in ('open', 'fixed', 'dismissed') else 'open'
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT id, ts, username, title_key, title_name, reason, comment, status "
                        "FROM reports WHERE status=? ORDER BY ts DESC LIMIT 300", (status,)).fetchall()
    conn.close()
    return {"reports": [{"id": r[0], "ts": r[1], "username": r[2] or '', "title_key": r[3] or '',
                         "title_name": r[4] or '', "reason": REPORT_REASONS.get(r[5], r[5]),
                         "comment": r[6] or '', "status": r[7]} for r in rows]}


@app.post("/api/admin/reports/{report_id}/resolve")
async def admin_report_resolve(request: Request, report_id: int, payload: dict):
    _require_admin(request)
    new_status = str(payload.get('status') or '')
    if new_status not in ('fixed', 'dismissed'):
        raise HTTPException(400, "status должен быть fixed или dismissed")
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute("UPDATE reports SET status=? WHERE id=? AND status='open'",
                       (new_status, report_id))
    conn.commit(); conn.close()
    if cur.rowcount == 0:
        raise HTTPException(404, "Открытая жалоба не найдена")
    return {"ok": True}

@app.delete("/api/admin/reports/{report_id}")
async def admin_report_delete(request: Request, report_id: int):
    _require_admin(request)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
    conn.commit(); conn.close()
    return {"ok": True}

@app.put("/api/admin/staff/{staff_id}")
async def admin_update_staff(request: Request, staff_id: str, payload: dict):
    """Редактирование данных человека в админке."""
    _require_admin(request)
    fields = ["name_ru", "name_en", "poster_url", "profession", "birth_date", "death_date", "facts_json"]
    updates = {}
    for f in fields:
        if f in payload:
            val = payload[f]
            if f == "facts_json" and isinstance(val, dict):
                val = json.dumps(val, ensure_ascii=False)
            updates[f] = str(val or "")
    if not updates:
        raise HTTPException(400, "Нет полей для обновления")
    try:
        conn = sqlite3.connect(DB_PATH)
        set_clause = ", ".join(f"{f}=?" for f in updates)
        conn.execute(f"UPDATE kp_staff SET {set_clause}, updated_at=? WHERE staff_id=?",
                     (*updates.values(), time.time(), str(staff_id)))
        conn.commit(); conn.close()
    except Exception as e:
        raise HTTPException(500, f"Ошибка обновления: {e}")
    return {"ok": True}


@app.put("/api/admin/title-details/{kp_id}")
async def admin_update_title_details(request: Request, kp_id: str, payload: dict):
    """Редактирование деталей тайтла (факты, трейлеры, сиквелы и т.д.)."""
    _require_admin(request)
    saved = await asyncio.to_thread(_load_kp_title_details, str(kp_id))
    if not saved:
        saved = {"facts": {}, "trailers": [], "similars": [], "sequels": []}
    if "facts" in payload and isinstance(payload["facts"], dict):
        saved["facts"].update(payload["facts"])
    for k in ("trailers", "similars", "sequels"):
        if k in payload and isinstance(payload[k], list):
            saved[k] = payload[k]
    await asyncio.to_thread(_save_kp_title_details, str(kp_id),
                            saved.get("facts", {}), saved.get("trailers", []),
                            saved.get("similars", []), saved.get("sequels", []))
    return {"ok": True}

# ==================== АДМИН: ЛЮДИ И ДЕТАЛИ ====================

def _people_stats_sync() -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        people = conn.execute("SELECT COUNT(*) FROM kp_staff").fetchone()[0]
        links = conn.execute("SELECT COUNT(*) FROM kp_person_films").fetchone()[0]
        titles = conn.execute("SELECT COUNT(DISTINCT kp_id) FROM kp_title_staff").fetchone()[0]
        with_poster = conn.execute("SELECT COUNT(*) FROM kp_staff WHERE poster_url != ''").fetchone()[0]
    finally:
        conn.close()
    return {"people": int(people), "links": int(links),
            "titles_with_staff": int(titles), "with_poster": int(with_poster)}


@app.get("/api/admin/people/stats")
async def admin_people_stats(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(_people_stats_sync)


def _people_list_sync(q: str, page: int, page_size: int) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        params: list = []
        where = ""
        if q:
            variants = _cyr_like_variants(q)
            where = " OR ".join(["(s.name_ru LIKE ? OR s.name_en LIKE ? OR s.staff_id = ?)"] * len(variants))
            params = []
            for v in variants:
                params += [f"%{v}%", f"%{v}%", str(q)]
        total = conn.execute(f"SELECT COUNT(*) FROM kp_staff s {where}", params).fetchone()[0]
        rows = conn.execute(f"""
            SELECT s.staff_id, s.name_ru, s.name_en, s.poster_url, s.profession, s.birth_date,
                   (SELECT COUNT(*) FROM kp_person_films t WHERE t.staff_id = s.staff_id) AS titles
            FROM kp_staff s {where}
            ORDER BY titles DESC, s.rowid DESC
            LIMIT ? OFFSET ?""", params + [page_size, (page - 1) * page_size]).fetchall()
    finally:
        conn.close()
    return {"total": int(total), "page": page, "page_size": page_size,
            "items": [{"staffId": r[0], "nameRu": r[1] or "", "nameEn": r[2] or "",
                       "posterUrl": r[3] or "", "profession": r[4] or "",
                       "birthDate": r[5] or "", "titles": int(r[6] or 0)} for r in rows]}


@app.get("/api/admin/people")
async def admin_people_list(request: Request, q: str = Query(''),
                            page: int = Query(1), page_size: int = Query(50)):
    _require_admin(request)
    page = max(1, page); page_size = max(1, min(page_size, 100))
    return await asyncio.to_thread(_people_list_sync, q.strip(), page, page_size)


@app.delete("/api/admin/people/{staff_id}")
async def admin_people_delete(request: Request, staff_id: str):
    _require_admin(request)
    if not staff_id.isdigit():
        raise HTTPException(400, "Некорректный ID")
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM kp_staff WHERE staff_id=?", (staff_id,))
        conn.execute("DELETE FROM kp_person_films WHERE staff_id=?", (staff_id,))
        cur = conn.execute("DELETE FROM kp_title_staff WHERE staff_id=?", (staff_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "links_removed": max(0, cur.rowcount or 0)}


@app.get("/api/admin/title-details/{kp_id}")
async def admin_get_title_details(request: Request, kp_id: str):
    _require_admin(request)
    kp_id = str(kp_id).strip()
    if not kp_id.isdigit():
        raise HTTPException(400, "Некорректный KP ID")
    det = await asyncio.to_thread(_load_kp_title_details, kp_id) or {
        "facts": {}, "trailers": [], "similars": [], "sequels": []}
    rec = await asyncio.to_thread(catalog_get_by_kp, kp_id)
    return {"kp_id": kp_id, "title": (rec or {}).get("title") or "",
            "poster": (rec or {}).get("poster") or "", **det}

# ==================== УПРАВЛЕНИЕ КЛЮЧАМИ ====================
def _mask_key(value: str) -> str:
    s = str(value or '')
    return (s[:6] + '…' + s[-4:]) if len(s) > 12 else '••••'

@app.post("/api/admin/catalog/cleanup")
async def admin_catalog_cleanup(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(catalog_cleanup_sync)

@app.post("/api/admin/catalog/rebuild-trigrams")
async def admin_catalog_rebuild_trigrams(request: Request):
    """Запускает (пере)постройку индекса для поиска с опечатками В ФОНЕ и
    сразу возвращает ответ — на каталоге 1.4+ млн записей сама перестройка
    может занять несколько минут, поэтому ждать её в HTTP-запросе не нужно
    (и рискованно — таймаут прокси/браузера). Прогресс смотри в
    /api/admin/overview -> trigram_index.rebuild, админка опрашивает это
    каждые 2.5с (см. admin.html)."""
    _require_admin(request)
    status = await asyncio.to_thread(trigram_index_stats)
    if status['rebuild']['running']:
        return {"ok": True, "msg": "уже выполняется", "started": False}
    asyncio.create_task(catalog_rebuild_trigrams())
    return {"ok": True, "msg": "перестройка запущена в фоне", "started": True}

@app.get("/api/admin/keys")
async def admin_keys_get(request: Request):
    _require_admin(request)

    def pool(api_name: str, name: str):
        return [{'masked': _mask_key(k)} for k in kpm.api_keys(api_name, name)]

    return {
        'kinopoisk_unofficial': {'site': pool('api1', 'site'), 'builder': pool('api1', 'builder')},
        'poiskkino': {'site': pool('api2', 'site'), 'builder': pool('api2', 'builder')},
        'tmdb_masked': _mask_key(kpm.TMDB_KEY) if kpm.TMDB_KEY else '',
        'limits': {'api1': kpm.API1_LIMIT, 'api2': kpm.API2_LIMIT},
    }

@app.post("/api/admin/catalog/delete")
async def admin_catalog_delete(request: Request, payload: dict):
    _require_admin(request)
    ids = payload.get('ids') if isinstance(payload.get('ids'), list) else None
    query = str(payload.get('query') or '').strip()
    dry = bool(payload.get('dry_run'))
    if not ids and not query:
        raise HTTPException(400, "Укажи query или ids")
    return await asyncio.to_thread(catalog_delete_sync, query or None, ids, dry)

@app.get("/api/admin/catalog/list")
async def admin_catalog_list(request: Request, q: str = Query(''), type: str = Query(''),
                             year_from: int = Query(0), year_to: int = Query(0),
                             missing_kp: bool = Query(False),
                             missing_poster: bool = Query(False),
                             missing_desc: bool = Query(False),
                             page: int = Query(1), page_size: int = Query(50)):
    _require_admin(request)
    page_size = max(1, min(page_size, 100))
    data = await asyncio.to_thread(
        catalog_admin_list_sync, q, type, year_from, year_to,
        missing_kp, page, page_size,
        0.0, False, '', 'pop',
        missing_poster, missing_desc
    )
    slim = []
    for it in data.pop('items'):
        srcs = it.get('sources') or {}
        slim.append({
            'id': it['id'], 'title': it['title'],
            'original_title': it.get('original_title') or '',
            'year': it.get('year') or '', 'type': it.get('type') or '',
            'poster': it.get('poster') or '', 'cover': it.get('cover') or '',
            'description': it.get('description') or '',
            'shortDescription': it.get('shortDescription') or '',
            'rating_kp': it.get('rating_kp'),
            'kinopoiskId': it.get('kinopoiskId') or '',
            'imdbId': it.get('imdbId') or '',
            'tmdbId': it.get('tmdbId') or '',
            'genres': it.get('genres') if isinstance(it.get('genres'), list) else [],
            'sources': {k: srcs.get(k) for k in ('kodik', 'anilibria')},
        })
    data['items'] = slim
    return data


@app.post("/api/admin/catalog/update")
async def admin_catalog_update(request: Request, payload: dict):
    _require_admin(request)
    cid = str(payload.get('id') or '').strip()
    fields = payload.get('fields') if isinstance(payload.get('fields'), dict) else {}
    if not cid or not fields:
        raise HTTPException(400, "Укажи id и fields")
    result = await asyncio.to_thread(catalog_admin_update_sync, cid, fields)
    if result is None:
        raise HTTPException(404, "Тайтл не найден, пустое название или нет полей для изменения")
    # Сбрасываем кэш деталей Кинопоиска для этого тайтла — иначе старое
    # описание/жанры будут показываться до 7 дней (TTL кэша)
    if result.get('kinopoiskId'):
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.execute("DELETE FROM cache WHERE key=?", (f"kp_details_{result['kinopoiskId']}",))
            conn.commit(); conn.close()
        except Exception:
            pass
    return {"ok": True, "item": result}

@app.post("/api/admin/catalog/create")
async def admin_catalog_create(request: Request, payload: dict):
    """Ручное создание тайтла в каталоге.
    season_card=true — отдельная карточка СЕЗОНА: для тайтлов, где Кинопоиск
    собрал все сезоны под одним id, а у Kodik сезоны — отдельные записи.
    Внешние id (КП/IMDB/TMDB) в этом случае НЕ пишутся наверх записи (иначе
    каталог склеил бы карточку сезона с основной карточкой сериала): KP ID
    уходит в sources.kinobox — плеер Kinobox по нему работает."""
    _require_admin(request)
    title = str(payload.get('title') or '').strip()
    if not title:
        raise HTTPException(400, "Название обязательно")
    season_card = bool(payload.get('season_card'))
    try:
        season = int(payload.get('season') or 0)
    except (TypeError, ValueError):
        season = 0

    def _genres(raw):
        if isinstance(raw, list):
            return [str(g).strip() for g in raw if str(g).strip()]
        if isinstance(raw, str):
            return [g.strip() for g in re.split(r'[,;]', raw) if g.strip()]
        return []

    kp_id = str(payload.get('kinopoisk_id') or '').strip()
    imdb_id = str(payload.get('imdb_id') or '').strip()
    tmdb_id = str(payload.get('tmdb_id') or '').strip()
    kodik_id = str(payload.get('kodik_id') or '').strip()
    kodik_link = str(payload.get('kodik_link') or '').strip()
    ani_id = str(payload.get('anilibria_id') or '').strip()
    ani_alias = str(payload.get('anilibria_alias') or '').strip()
    year = str(payload.get('year') or '').strip()
    mtype = str(payload.get('type') or '').strip()

    # --- защита от дублей ---
    # Обычная карточка: дубли по внешним id и названию+году запрещены.
    # Сезонная: тот же KP ID разрешён (в этом весь смысл), но запрещено
    # точное совпадение названия+года — сезон должен отличаться суффиксом.
    if not season_card:
        dup = None
        if kp_id:
            try:
                dup = await asyncio.to_thread(catalog_get_by_kp, kp_id)
            except Exception:
                dup = None
        if dup is None:
            try:
                cand = await asyncio.to_thread(catalog_get_by_title_norm, normalize_title(title))
            except Exception:
                cand = None
            cand_year = str((cand or {}).get('year') or '')[:4]
            if cand and (cand_year == year[:4] or (not cand_year and not year)):
                dup = cand
        if dup:
            raise HTTPException(409, f"Тайтл «{dup.get('title')}» ({dup.get('year')}, id={dup.get('id')}) "
                                     f"уже есть в каталоге — отредактируй его вместо создания дубля")
    else:
        try:
            cand = await asyncio.to_thread(catalog_get_by_title_norm, normalize_title(title))
        except Exception:
            cand = None
        cand_year = str((cand or {}).get('year') or '')[:4]
        if cand and (cand_year == year[:4] or (not cand_year and not year)):
            raise HTTPException(409, f"Карточка с названием «{title}» уже есть ({cand.get('year')}, id={cand.get('id')}). "
                                     f"Для отдельного сезона добавь к названию «(N сезон)»")

    sources = {}
    if season_card:
        if kp_id:
            sources["kinobox"] = {"kinopoiskId": kp_id}
        if kodik_id or kodik_link:
            sources["kodik"] = {"link": kodik_link, "id": kodik_id, "idType": "kodik"}
        if ani_id or ani_alias:
            sources["anilibria"] = {"alias": ani_alias, "id": ani_id}
    else:
        sources["kinobox"] = ({"kinopoiskId": kp_id} if kp_id else True)
        if kp_id:
            sources["kinopoisk"] = {"id": kp_id}
        if kodik_id or kodik_link:
            sources["kodik"] = {"link": kodik_link, "id": kodik_id, "idType": "kodik"}
        if ani_id or ani_alias:
            sources["anilibria"] = {"alias": ani_alias, "id": ani_id}

    item = {
        "title": title,
        "original_title": str(payload.get('original_title') or ''),
        "alternative_titles": [],
        "year": year,
        "type": mtype,
        "poster": str(payload.get('poster') or ''),
        "cover": str(payload.get('cover') or ''),
        "description": str(payload.get('description') or ''),
        "shortDescription": str(payload.get('short_description') or ''),
        "genres": _genres(payload.get('genres')),
        "kinopoiskId": ('' if season_card else kp_id),
        "imdbId": ('' if season_card else imdb_id),
        "tmdbId": ('' if season_card else tmdb_id),
        "sources": sources,
    }
    try:
        rating = payload.get('rating_kp')
        if rating not in (None, ''):
            item['rating_kp'] = float(rating)
    except (TypeError, ValueError):
        pass

    try:
        await catalog_upsert([item])
    except Exception as exc:
        logger.warning("[admin-create] upsert failed: %s", exc)
        raise HTTPException(500, f"Не удалось записать тайтл в каталог: {exc}")

    rec = None
    try:
        recs = await catalog_get_by_items([item]) or []
        rec = recs[0] if recs else None
    except Exception:
        pass
    if rec is None:
        try:
            rec = await asyncio.to_thread(catalog_get_by_title_norm, normalize_title(title))
        except Exception:
            rec = None

    # Авторезолв — только для обычных карточек: для сезонной он по названию
    # нашёл бы ОСНОВНУЮ запись Kodik (все сезоны) и затёр вручную указанную
    # ссылку на конкретный сезон.
    resolved_sources = None
    if payload.get('resolve') and not season_card:
        try:
            ck = "playable_sources_v5_" + "|".join([normalize_title(title), year, mtype,
                                                    normalize_title(item['original_title'])])
            conn = sqlite3.connect(DB_PATH)
            conn.execute("DELETE FROM cache WHERE key=?", (ck,))
            conn.commit(); conn.close()
            res = await _resolve_playable_sources(title, year, mtype, item['original_title'])
            resolved_sources = (res or {}).get("sources")
        except Exception as exc:
            logger.warning("[admin-create] resolve failed: %s", exc)

    return {"ok": True, "item": rec, "resolved_sources": resolved_sources, "season_card": season_card}


@app.get("/api/admin/api-test")
async def admin_api_test(request: Request, source: str = Query(...), q: str = Query(...),
                         limit: int = Query(20)):
    """Сырой поиск по источнику для API-тестера в админке. В каталог ничего
    не пишет. Кинопоиск тратит квоту ключей (повтор — из кэша провайдера)."""
    _require_admin(request)
    q = (q or '').strip()
    if not q:
        raise HTTPException(400, "Пустой запрос")
    limit = max(1, min(int(limit), 50))

    if source == 'kodik':
        parser = get_kodik_parser()
        if parser is None:
            raise HTTPException(503, "Парсер Kodik недоступен (библиотека anime_parsers_ru?)")

        def _run():
            return parser.search(title=q, include_material_data=True) or []
        try:
            raw = await asyncio.to_thread(_run)
        except Exception as exc:
            raise HTTPException(502, f"Kodik: {exc}")
        return {"source": "kodik", "query": q, "count": len(raw), "items": raw}

    if source == 'anilibria':
        client = await _get_http_client()
        r = await client.get(f"{ANILIBERTY_BASE}/app/search/releases", params={"query": q})
        if r.status_code != 200:
            raise HTTPException(502, f"Aniliberty ответил HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception:
            raise HTTPException(502, "Aniliberty вернул не-JSON")
        items = data if isinstance(data, list) else (data.get("data") or [])
        return {"source": "anilibria", "query": q, "http_status": r.status_code,
                "count": len(items), "items": items}

    if source == 'tmdb':
        if not TMDB_API_KEY:
            raise HTTPException(503, "Ключ TMDB не задан")
        data = await _tmdb_get("/search/multi", {"query": q})
        if not data:
            raise HTTPException(502, "TMDB не ответил")
        items = data.get("results") or []
        return {"source": "tmdb", "query": q, "count": len(items),
                "total_results": data.get("total_results"), "items": items}

    if source == 'tmdb_id':
        if not TMDB_API_KEY:
            raise HTTPException(503, "Ключ TMDB не задан")
        if not q.isdigit():
            raise HTTPException(400, "Для поиска по ID укажи число")
        found = []
        for t in ('movie', 'tv'):
            data = await _tmdb_get(f"/{t}/{q}")
            if isinstance(data, dict) and (data.get('title') or data.get('name')):
                ext = await _tmdb_get(f"/{t}/{q}/external_ids")
                found.append({"media_type": t, "details": data, "external_ids": ext or {}})
        if not found:
            raise HTTPException(404, "TMDB не нашёл ни фильма, ни сериала с таким id")
        return {"source": "tmdb_id", "query": q, "count": len(found), "items": found}

    if source == 'kp':
        try:
            results = await kp_provider.search(q, limit=limit)
        except Exception as exc:
            raise HTTPException(502, f"Кинопоиск не ответил: {exc}")
        results = results if isinstance(results, list) else []
        return {"source": "kp", "query": q, "count": len(results), "items": results}

    if source == 'persons':
        try:
            results = await kp_provider.search_persons(q)
        except Exception as exc:
            raise HTTPException(502, f"Кинопоиск не ответил: {exc}")
        results = results if isinstance(results, list) else []
        return {"source": "persons", "query": q, "count": len(results), "items": results}

    raise HTTPException(400, "Источник должен быть: kodik | anilibria | tmdb | tmdb_id | kp | persons")

@app.post("/api/admin/catalog/recheck")
async def admin_catalog_recheck(request: Request, payload: dict):
    """Пересканировать источники тайтла: сбрасывает его кэш резолва плееров
    (playable_sources) и заново опрашивает Kodik/Anilibria/Кинопоиск.
    Кэш деталей Кинопоиска не трогаем — это отдельная квота."""
    _require_admin(request)
    cid = str(payload.get('id') or '').strip()
    if not cid:
        raise HTTPException(400, "Укажи id")
    rec = await asyncio.to_thread(catalog_get_by_field, 'canonical_id', cid)
    if not rec:
        raise HTTPException(404, "Тайтл не найден в каталоге")
    title = rec.get('title') or ''
    year = rec.get('year') or ''
    mtype = rec.get('type') or ''
    orig = rec.get('original_title') or ''
    cache_key = "playable_sources_v5_" + "|".join(
        [normalize_title(title), str(year or ''), str(mtype or ''), normalize_title(orig)])
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM cache WHERE key=?", (cache_key,))
        conn.commit(); conn.close()
    except Exception:
        pass
    result = await _resolve_playable_sources(title, year, mtype, orig)
    # Если резолв дал kinopoiskId — сразу прогоняем через api_kp_details,
    # чтобы каталог пополнился полными данными (факты, трейлеры, состав)
    if result.get("kinopoiskId") and not result.get("details_filled"):
        try:
            await api_kp_details(result["kinopoiskId"])
            result["details_filled"] = True
        except Exception:
            pass
    result = result or {}
    # Сбрасываем кэш деталей — recheck должен обновить и их тоже
    if cid:
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.execute("DELETE FROM cache WHERE key=?", (f"kp_details_{result.get('kinopoiskId', '')}",))
            conn.execute("DELETE FROM cache WHERE key LIKE ?", (f"kp_details_%",))
            if result.get('kinopoiskId'):
                conn.execute("DELETE FROM kp_title_details WHERE kp_id=?", (str(result['kinopoiskId']),))
                conn.execute("DELETE FROM kp_title_staff WHERE kp_id=?", (str(result['kinopoiskId']),))
            conn.commit(); conn.close()
        except Exception:
            pass
    return {"ok": True, "sources": result.get("sources", {}),
            "kinopoiskId": result.get("kinopoiskId", "")}

@app.post("/api/admin/keys/save")
async def admin_keys_save(request: Request, payload: dict):
    _require_admin(request)
    try:
        with open(kpm.KEYS_FILE, encoding='utf-8') as f:
            doc = json.load(f)
    except Exception:
        raise HTTPException(500, f"Не удалось прочитать {kpm.KEYS_FILE}")

    def lines_of(raw):
        if isinstance(raw, str):
            return [x.strip() for x in raw.splitlines() if x.strip()]
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        return []

    ku = payload.get('kinopoisk_unofficial') or {}
    pk = payload.get('poiskkino') or {}
    added_total = 0
    for section, src in (('kinopoisk_unofficial', ku), ('poiskkino', pk)):
        dst = doc.setdefault(section, {})
        for field, key_in_file in (('site', 'site_keys'), ('builder', 'builder_keys')):
            got = lines_of(src.get(field))
            if not got:
                continue
            # ФИКС (был баг с потерей ключей): раньше dst[key_in_file] = got
            # ЗАМЕНЯЛ весь список — вставка одного ключа стирала остальные.
            # Теперь новые ключи ДОПИСЫВАЮТСЯ к существующим, дубликаты по
            # значению игнорируются, порядок существующих не меняется.
            # Удаление ключей — кнопкой в таблице статуса (keys/remove).
            existing = [str(x).strip() for x in (dst.get(key_in_file) or [])
                        if str(x).strip()]
            fresh = [g for g in got if g not in existing]
            added_total += len(fresh)
            dst[key_in_file] = existing + fresh
    tmdb = str(payload.get('tmdb') or '').strip()
    if tmdb:
        doc['tmdb'] = tmdb

    tmp = kpm.KEYS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, kpm.KEYS_FILE)
    kpm.reload_keys()
    return {"ok": True, "added": added_total, "usage": usage_status()}

def _key_params(payload: dict):
    api = str(payload.get("api") or "")
    pool = str(payload.get("pool") or "")
    idx = payload.get("index")
    if api not in ("api1", "api2") or pool not in ("site", "builder") \
            or not isinstance(idx, int) or idx < 0:
        raise HTTPException(400, "Укажи api (api1/api2), pool (site/builder) и index")
    if idx >= len(kpm.api_keys(api, pool)):
        raise HTTPException(404, "Ключ с таким index не найден")
    return api, pool, idx


@app.get("/api/admin/keys/status")
async def admin_keys_status(request: Request):
    """Статус каждого ключа: маска, дневные счётчики, исчерпан ли."""
    _require_admin(request)
    u = usage_status()
    out = {}
    for api in ("api1", "api2"):
        out[api] = {}
        for pool in ("site", "builder"):
            keys = kpm.api_keys(api, pool)
            items = ((u.get(api) or {}).get(pool) or {}).get("keys") or []
            rows = []
            for idx, key in enumerate(keys):
                st = items[idx] if idx < len(items) else {}
                rows.append({"index": idx, "masked": _mask_key(key),
                             "used": st.get("used", 0), "limit": st.get("limit"),
                             "remaining": st.get("remaining"),
                             "exhausted": bool(st.get("exhausted"))})
            out[api][pool] = {"configured": bool(keys), "keys": rows}
    return out


@app.post("/api/admin/keys/test")
async def admin_keys_test(request: Request, payload: dict):
    _require_admin(request)
    api, pool, idx = _key_params(payload)
    return await kpm.test_key(api, pool, idx)


@app.post("/api/admin/keys/reset-day")
async def admin_keys_reset_day(request: Request, payload: dict):
    _require_admin(request)
    api, pool, idx = _key_params(payload)
    name = kpm.key_usage_name(api, pool, idx)
    if not name:
        raise HTTPException(404, "Ключ не найден")
    kpm.reset_day(name)
    return {"ok": True}

@app.post("/api/admin/keys/reset-day-all")
async def admin_keys_reset_day_all(request: Request):
    """Сбросить дневные локальные счётчики ВСЕХ ключей разом. Реальные квоты
    Кинопоиска это не возвращает — только починка сбившихся локальных цифр."""
    _require_admin(request)
    n = 0
    for api in ("api1", "api2"):
        for pool in ("site", "builder"):
            for idx in range(len(kpm.api_keys(api, pool))):
                name = kpm.key_usage_name(api, pool, idx)
                if name:
                    kpm.reset_day(name)
                    n += 1
    return {"ok": True, "reset": n}

@app.get("/api/admin/keys/history")
async def admin_keys_history(request: Request, days: int = Query(14)):
    _require_admin(request)
    raw = kpm.usage_history(max(1, min(int(days), 90)))
    # Счётчики теперь общие по значению ключа; для таблицы возвращаем
    # привычные метки "api:pool:idx" по первому пулу, где ключ встречается.
    labels = {}
    for api in ("api1", "api2"):
        for pool in ("site", "builder"):
            for idx in range(len(kpm.api_keys(api, pool))):
                labels.setdefault(kpm.key_usage_name(api, pool, idx), f"{api}:{pool}:{idx}")
    return {"history": {labels.get(name, name): rows for name, rows in (raw or {}).items()}}


@app.post("/api/admin/keys/remove")
async def admin_keys_remove(request: Request, payload: dict):
    """Удаление ОДНОГО ключа: правит api_keys.json, перезагружает конфиг
    на лету и сдвигает дневные счётчики пула (они привязаны к индексу)."""
    _require_admin(request)
    api, pool, idx = _key_params(payload)
    section = "kinopoisk_unofficial" if api == "api1" else "poiskkino"
    field = f"{pool}_keys"
    try:
        with open(kpm.KEYS_FILE, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        raise HTTPException(500, f"Не удалось прочитать {kpm.KEYS_FILE}")
    keys = [str(x).strip() for x in ((doc.get(section) or {}).get(field) or [])
            if str(x).strip()]
    if idx >= len(keys):
        raise HTTPException(404, "Ключ не найден в api_keys.json")
    removed = keys.pop(idx)
    doc.setdefault(section, {})[field] = keys
    tmp = kpm.KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, kpm.KEYS_FILE)
    kpm.reload_keys()
    return {"ok": True, "removed": _mask_key(removed), "left": len(keys)}

# ==================== АДМИНКА ====================
ADMIN_COOKIE = "mediaserver_admin"
ADMIN_SESSION_TTL = 60 * 60 * 12  # 12 часов, как и раньше
# ADMIN_PATH задаётся в начале файла (нужен и в _GATE_EXEMPT, и здесь).


def _admin_check(request: Request):
    """(status, сообщение) при проблемах с сессией, иначе (None, None)."""
    if not ADMIN_PASSWORD:
        return 403, "Админка отключена: задай admin.password в api_keys.json"
    token = request.cookies.get(ADMIN_COOKIE)
    if not token:
        return 401, "Требуется вход администратора"
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT expires_at FROM admin_sessions WHERE token_hash=?",
                            (_session_hash(token),)).fetchone()
        if not row:
            return 401, "Требуется вход администратора"
        if row[0] < time.time():
            conn.execute("DELETE FROM admin_sessions WHERE token_hash=?", (_session_hash(token),))
            conn.commit()
            return 401, "Сессия истекла, войди заново"
    finally:
        conn.close()
    return None, None


def _require_admin(request: Request):
    status, msg = _admin_check(request)
    if status:
        raise HTTPException(status, msg)


def _audit(ip: str, action: str, status_code: int = 0) -> None:
    """Журнал действий админа. Ошибка записи не должна ломать запрос."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("INSERT INTO admin_audit_log(ts, ip, action, status) VALUES(?,?,?,?)",
                     (time.time(), ip, action, status_code))
        conn.commit(); conn.close()
    except Exception:
        pass


# Шлюз админ-API: любой путь /api/admin/* (кроме login/logout) не пускается
# без валидной сессии НА УРОВНЕ MIDDLEWARE. Это страховка на случай, если
# в каком-то эндпоинте (включая будущие) забыли вызвать _require_admin.
# Заодно все изменяющие запросы (POST/DELETE) автоматически пишутся в журнал,
# включая попытки входа в админку (успешные и нет).
_ADMIN_GATE_EXEMPT = ('/api/admin/login', '/api/admin/logout')


@app.middleware('http')
async def admin_gate_middleware(request: Request, call_next):
    path = request.url.path
    ip = request.client.host if request.client else ''
    if path == '/api/admin/login':
        response = await call_next(request)
        _audit(ip, 'login_ok' if response.status_code == 200 else 'login_failed', response.status_code)
        return response
    if path.startswith('/api/admin/') and path not in _ADMIN_GATE_EXEMPT:
        status, msg = _admin_check(request)
        if status:
            return JSONResponse({'detail': msg}, status_code=status)
        response = await call_next(request)
        if request.method not in ('GET', 'HEAD'):
            _audit(ip, f"{request.method} {path}", response.status_code)
        return response
    return await call_next(request)

# Режим обслуживания: всем 503, кроме админки и её API (иначе режим не
# выключить). Регистрируется ПОСЛЕДНИМ => выполняется ПЕРВЫМ (в Starlette
# последний добавленный middleware — самый внешний). Заголовки безопасности
# ставим вручную: ранний return не проходит через security_headers.
_MAINT_EXEMPT = (ADMIN_PATH, '/api/admin/', '/favicon')


@app.middleware('http')
async def maintenance_middleware(request: Request, call_next):
    if setting('maintenance_mode'):
        path = request.url.path
        if not any(path == p or path.startswith(p) for p in _MAINT_EXEMPT):
            message = str(setting('maintenance_message') or 'Идут технические работы.')
            headers = {'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff',
                       'Referrer-Policy': 'strict-origin-when-cross-origin'}
            if path.startswith('/api/'):
                return JSONResponse({'detail': message, 'maintenance': True},
                                    status_code=503, headers=headers)
            page = ('<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>Технические работы</title></head>'
                    '<body style="background:#050506;color:#f4f4f6;font-family:system-ui,sans-serif;'
                    'display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0">'
                    '<div style="text-align:center;max-width:480px;padding:24px">'
                    '<div style="font-size:48px">🛠</div>'
                    f'<h1 style="font-size:22px;margin:12px 0">{html.escape(message)}</h1>'
                    '<p style="color:#9a9aa4;font-size:14px">Сайт временно недоступен. Попробуй позже.</p>'
                    '</div></body></html>')
            return HTMLResponse(page, status_code=503, headers=headers)
    return await call_next(request)

# ==================== TELEGRAM-УВЕДОМЛЕНИЯ ====================

_TG_CFG_CACHE = {'ts': 0.0, 'token': '', 'chat': ''}

def _tg_config() -> tuple[str, str]:
    """Читает telegram-настройки прямо из api_keys.json — не зависит от
    внутренней структуры kinopoisk_provider.KEYS. Кэш 15с: файл не
    открывается на каждой жалобе, но правки подхватываются почти сразу."""
    now = time.time()
    if now - _TG_CFG_CACHE['ts'] < 15:
        return _TG_CFG_CACHE['token'], _TG_CFG_CACHE['chat']
    _TG_CFG_CACHE['ts'] = now
    try:
        with open(kpm.KEYS_FILE, encoding='utf-8') as f:
            tg = (json.load(f).get('telegram') or {})
        _TG_CFG_CACHE['token'] = str(tg.get('bot_token') or '')
        _TG_CFG_CACHE['chat'] = str(tg.get('chat_id') or '')
    except Exception as exc:
        logger.warning("[telegram] не смог прочитать %s: %s", kpm.KEYS_FILE, exc)
    if not _TG_CFG_CACHE['token'] or not _TG_CFG_CACHE['chat']:
        logger.warning("[telegram] секция telegram пуста: token=%s, chat_id=%r",
                       'задан' if _TG_CFG_CACHE['token'] else 'ПУСТО',
                       _TG_CFG_CACHE['chat'] or 'ПУСТО')
    return _TG_CFG_CACHE['token'], _TG_CFG_CACHE['chat']


async def _tg_send(text: str) -> bool:
    """Не должна ломать запрос — ошибки глотаем, но пишем в лог."""
    token, chat = _tg_config()
    if not token or not chat:
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage",
                             json={"chat_id": chat, "text": text[:3900]})
        if r.status_code != 200:
            logger.warning("[telegram] Telegram ответил HTTP %s: %s", r.status_code, r.text[:300])
            return False
        return True
    except Exception as exc:
        logger.warning("[telegram] send failed: %s", exc)
        return False


def _notify(text: str) -> None:
    """Fire-and-forget: запрос не ждёт Telegram."""
    try:
        asyncio.create_task(_tg_send(text))
    except Exception:
        logger.warning("[telegram] notify schedule failed")


@app.get("/api/admin/telegram")
async def admin_telegram_get(request: Request):
    _require_admin(request)
    token, chat = _tg_config()
    return {"configured": bool(token and chat), "chat_id": chat, "token_masked": _mask_key(token) if token else ''}


@app.post("/api/admin/telegram")
async def admin_telegram_save(request: Request, payload: dict):
    _require_admin(request)
    try:
        with open(kpm.KEYS_FILE, encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        raise HTTPException(500, f"Не удалось прочитать {kpm.KEYS_FILE}")
    tg = doc.setdefault('telegram', {})
    if str(payload.get('bot_token') or ''):
        tg['bot_token'] = str(payload.get('bot_token'))
    if str(payload.get('chat_id') or '').strip():
        tg['chat_id'] = str(payload.get('chat_id')).strip()
    if payload.get('clear'):
        doc.pop('telegram', None)
    tmp = kpm.KEYS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, kpm.KEYS_FILE)
    kpm.load_keys()
    ok = False
    msg = ''
    if payload.get('test'):
        ok = await _tg_send("✅ MediaServer: тест уведомлений — всё работает.")
        if not ok:
            msg = '401 — неверный токен; 400 — неверный chat_id или не запущен бот (/start у бота).'
    return {"ok": True, "sent": ok, "msg": msg}


async def _builder_watch():
    was = None
    while True:
        await asyncio.sleep(60)
        try:
            s = BUILDER.status().get('state')
            if s != was:
                if s == 'quota':
                    _notify("⚠️ Сборщик: суточный лимит ключей исчерпан. Прогресс сохранён, завтра продолжится с того же места.")
                elif s == 'error':
                    _notify("💥 Сборщик перешёл в состояние 'error'. Смотри логи во вкладке «Обзор».")
                elif s == 'running' and was == 'quota':
                    _notify("▶️ Сборщик продолжил работу после сброса лимита.")
            was = s
        except Exception:
            pass


@app.get("/api/admin/audit")
async def admin_audit(request: Request, limit: int = Query(100)):
    _require_admin(request)
    limit = max(1, min(int(limit), 500))
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("SELECT ts, ip, action, status FROM admin_audit_log "
                            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return {"entries": [{"ts": r[0], "ip": r[1] or "", "action": r[2], "status": int(r[3] or 0)}
                        for r in rows]}

# ==================== УПРАВЛЕНИЕ КЭШЕМ (cache.db) ====================

def _cache_stats_sync() -> dict:
    """Статистика кэша: сколько записей, размер файла, разбиение по группам.
    Группа — часть ключа до первого ':' (или '_', если ':' нет): так видны
    отдельные зоны кэша (главная, поиск, детали и т.д.) без зашивания
    списка всех ключей в код."""
    conn = sqlite3.connect(DB_PATH)
    groups: dict[str, int] = {}
    total, oldest = 0, None
    try:
        total = conn.execute('SELECT COUNT(*) FROM cache').fetchone()[0]
        if total:
            for key, ts in conn.execute('SELECT key, timestamp FROM cache'):
                g = key.split(':', 1)[0] if ':' in key else (key.split('_', 1)[0] if '_' in key else key)
                groups[g] = groups.get(g, 0) + 1
                if oldest is None or ts < oldest:
                    oldest = ts
    finally:
        conn.close()
    try:
        size = os.path.getsize(DB_PATH)
    except OSError:
        size = 0
    return {'total': int(total), 'size_bytes': int(size), 'oldest_ts': oldest,
            'groups': [{'name': k, 'count': v} for k, v in
                       sorted(groups.items(), key=lambda x: -x[1])]}


def _cache_clear_sync(group: str = '', prefix: str = '', older_days: float = 0,
                      all_flag: bool = False) -> dict:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    deleted = 0
    try:
        if all_flag:
            deleted = conn.execute('DELETE FROM cache').rowcount
        elif group:
            deleted = conn.execute('DELETE FROM cache WHERE key=? OR key LIKE ?',
                                   (group, group + ':%')).rowcount
        elif prefix:
            deleted = conn.execute('DELETE FROM cache WHERE key LIKE ?',
                                   ('%' + prefix + '%',)).rowcount
        elif older_days:
            deleted = conn.execute('DELETE FROM cache WHERE timestamp < ?',
                                   (time.time() - float(older_days) * 86400,)).rowcount
        conn.commit()
        # DELETE не уменьшает файл на диске — после большой чистки поджимаем.
        # VACUUM может не пройти при конкурентной записи — не критично, молча
        # пропускаем (в следующий раз освободится).
        if deleted > 500:
            try:
                conn.execute('VACUUM')
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    return {'deleted': max(0, int(deleted))}


@app.get("/api/admin/cache/stats")
async def admin_cache_stats(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(_cache_stats_sync)


@app.post("/api/admin/cache/clear")
async def admin_cache_clear(request: Request, payload: dict):
    _require_admin(request)
    group = str(payload.get('group') or '').strip()
    prefix = str(payload.get('prefix') or '').strip()
    days = payload.get('older_days') or 0
    all_flag = bool(payload.get('all'))
    if not (all_flag or group or prefix or days):
        raise HTTPException(400, "Укажи all, group, prefix или older_days")
    return await asyncio.to_thread(_cache_clear_sync, group, prefix, float(days), all_flag)

# ==================== НАСТРОЙКИ САЙТА (белый список) ====================

# Менять из админки можно ТОЛЬКО ключи из этого списка — защита от
# «настроек», ломающих сайт. Формат: ключ -> (тип, значение по умолчанию).
_SETTINGS_WHITELIST = {
    'maintenance_mode': (bool, False),
    'maintenance_message': (str, 'Идут технические работы. Скоро вернёмся.'),
    'home_cache_ttl_min': (int, 20),
    'kp_cache_ttl_days': (int, 7),
    'search_results_limit': (int, 30),
    'home_kp_lookups': (int, 24),
}
_SETTINGS_RANGES = {'home_cache_ttl_min': (1, 720), 'kp_cache_ttl_days': (1, 30),
                    'search_results_limit': (10, 50), 'home_kp_lookups': (0, 60)}
_SETTINGS_CACHE = {'ts': 0.0, 'values': {}}
_SETTINGS_TTL = 15.0  # перечитывание из БД не чаще раза в 15с


def _load_settings(force: bool = False) -> dict:
    now = time.time()
    if not force and now - _SETTINGS_CACHE['ts'] < _SETTINGS_TTL:
        return _SETTINGS_CACHE['values']
    stored = {}
    try:
        conn = sqlite3.connect(DB_PATH)
        stored = {r[0]: r[1] for r in conn.execute('SELECT key, value FROM settings').fetchall()}
        conn.close()
    except Exception:
        pass
    values = {}
    for key, (typ, default) in _SETTINGS_WHITELIST.items():
        raw = stored.get(key)
        if raw is None:
            values[key] = default
            continue
        try:
            if typ is bool:
                values[key] = str(raw).lower() in ('1', 'true', 'yes', 'on')
            elif typ is int:
                values[key] = int(float(raw))
            else:
                values[key] = str(raw)
        except (TypeError, ValueError):
            values[key] = default
    _SETTINGS_CACHE['values'] = values
    _SETTINGS_CACHE['ts'] = now
    return values


def setting(key: str):
    return _load_settings().get(key, (_SETTINGS_WHITELIST.get(key) or (None, None))[1])


@app.get("/api/admin/settings")
async def admin_settings_get(request: Request):
    _require_admin(request)
    return {"settings": _load_settings(force=True),
            "types": {k: v[0].__name__ for k, v in _SETTINGS_WHITELIST.items()}}


@app.post("/api/admin/settings")
async def admin_settings_save(request: Request, payload: dict):
    _require_admin(request)
    incoming = payload.get('settings') if isinstance(payload.get('settings'), dict) else {}
    applied = {}
    conn = sqlite3.connect(DB_PATH)
    for key, (typ, _default) in _SETTINGS_WHITELIST.items():
        if key not in incoming:
            continue
        raw = incoming[key]
        try:
            if typ is bool:
                val = '1' if (raw is True or str(raw).lower() in ('1', 'true', 'on', 'yes')) else '0'
            elif typ is int:
                iv = int(raw)
                lo, hi = _SETTINGS_RANGES.get(key, (0, 10 ** 9))
                val = str(max(lo, min(hi, iv)))
            else:
                val = str(raw)[:300]
        except (TypeError, ValueError):
            continue
        conn.execute('INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)', (key, val))
        applied[key] = val
    conn.commit(); conn.close()
    values = _load_settings(force=True)  # применяется мгновенно, без ожидания TTL
    return {"ok": True, "applied": applied, "settings": values}


# ==================== БЭКАПЫ ====================

BACKUP_DIR = os.getenv('BACKUP_DIR', 'backups')
BACKUP_KEEP = max(1, int(os.getenv('BACKUP_KEEP', '10')))


def _backup_db_file_sync(src_path: str, tmp_path: str) -> None:
    """Копия живой SQLite-БД через официальный Backup API: даёт
    согласованное состояние даже при активных записях. Простое копирование
    файла при WAL-режиме (а catalog.db в нём) может дать битую копию."""
    src = sqlite3.connect(src_path, timeout=30)
    dst = sqlite3.connect(tmp_path)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close(); dst.close()


def _create_backup_sync() -> dict:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = time.strftime('backup_%Y%m%d_%H%M%S') + '.zip'
    zpath = os.path.join(BACKUP_DIR, name)
    # cache.db (детали КП, кэш поиска/главной) в бэкап не входит: он
    # полностью пересоздаётся за день работы, а весит как каталог.
    # Данные пользователей живут в cache.db-таблицах users/user_state —
    # копируем их отдельным лёгким дампом.
    targets = [(CATALOG_DB_PATH, True),
               (kpm.KEYS_FILE, False), (AC.CODES_FILE, False)]
    files = []
    tmp_db = zpath + '.dbtmp'
    try:
        with zipfile.ZipFile(zpath + '.tmp', 'w', zipfile.ZIP_DEFLATED) as zf:
            # лёгкий SQL-дамп таблиц пользователей (сессии не бэкапим)
            try:
                dump = io.StringIO()
                conn = sqlite3.connect(DB_PATH)
                for line in conn.iterdump():
                    if line.startswith(('INSERT INTO', 'CREATE TABLE', 'BEGIN', 'COMMIT')) \
                            and not any(t in line for t in ('INSERT INTO "sessions"', 'INSERT INTO "cache"', 'INSERT INTO "admin_audit_log"', 'INSERT INTO "admin_sessions"')):
                        dump.write(line + '\n')
                conn.close()
                zf.writestr('users_dump.sql', dump.getvalue())
                files.append('users_dump.sql')
            except Exception as exc:
                logger.warning('[backup] users dump failed: %s', exc)
            for path, is_db in targets:
                if not os.path.exists(path):
                    continue
                arc = os.path.basename(path)
                if is_db:
                    _backup_db_file_sync(path, tmp_db)
                    zf.write(tmp_db, arc)
                    try: os.remove(tmp_db)
                    except OSError: pass
                else:
                    zf.write(path, arc)
                files.append(arc)
        os.replace(zpath + '.tmp', zpath)
    except Exception:
        for junk in (zpath + '.tmp', tmp_db):
            try: os.remove(junk)
            except OSError: pass
        raise
    try:
        zips = sorted(f for f in os.listdir(BACKUP_DIR)
                      if f.startswith('backup_') and f.endswith('.zip'))
        for old in zips[:-BACKUP_KEEP]:
            try: os.remove(os.path.join(BACKUP_DIR, old))
            except OSError: pass
    except OSError:
        pass
    return {'name': name, 'files': files, 'size_bytes': os.path.getsize(zpath)}


@app.get("/api/admin/backups")
async def admin_backups_list(request: Request):
    _require_admin(request)
    out = []
    if os.path.isdir(BACKUP_DIR):
        for f in sorted(os.listdir(BACKUP_DIR), reverse=True):
            if f.startswith('backup_') and f.endswith('.zip'):
                p = os.path.join(BACKUP_DIR, f)
                try:
                    st = os.stat(p)
                    out.append({'name': f, 'size_bytes': st.st_size, 'created_at': st.st_mtime})
                except OSError:
                    pass
    return {'backups': out[:50], 'keep': BACKUP_KEEP}


@app.post("/api/admin/backups/create")
async def admin_backups_create(request: Request):
    _require_admin(request)
    return await asyncio.to_thread(_create_backup_sync)


@app.get("/api/admin/backups/download/{name}")
async def admin_backups_download(request: Request, name: str):
    _require_admin(request)
    # строгая маска имени = защита от path traversal (../../etc/passwd)
    if not re.fullmatch(r'backup_\d{8}_\d{6}\.zip', name):
        raise HTTPException(400, 'Некорректное имя файла')
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.isfile(path):
        raise HTTPException(404, 'Бэкап не найден')
    from fastapi.responses import FileResponse
    return FileResponse(path, media_type='application/zip', filename=name)


@app.delete("/api/admin/backups/{name}")
async def admin_backups_delete(request: Request, name: str):
    _require_admin(request)
    if not re.fullmatch(r'backup_\d{8}_\d{6}\.zip', name):
        raise HTTPException(400, 'Некорректное имя файла')
    path = os.path.join(BACKUP_DIR, name)
    if os.path.isfile(path):
        os.remove(path)
        return {'ok': True}
    raise HTTPException(404, 'Бэкап не найден')

@app.get("/api/admin/search/debug")
async def admin_search_debug(request: Request, q: str = Query(...)):
    """Диагностика поиска с таймингами: что и за сколько вернул каждый
    источник, и каким путём пойдёт пользовательский /api/search/global.
    Внимание: выполняет РЕАЛЬНЫЙ поиск (найденное сохраняется в каталог,
    как при поиске пользователя); поиск Кинопоиска идёт через кэш, если
    этот же запрос уже спрашивали."""
    _require_admin(request)
    query = (q or '').strip()
    if not query:
        raise HTTPException(400, "Пустой запрос")
    timings: dict = {}
    kp_cached = get_cache_kp(f"kp_search_full_v2_{normalize_title(query)}", KP_SEARCH_TTL_FULL)
    t0 = time.perf_counter()
    local = await catalog_search(query, 30)
    timings['local'] = round((time.perf_counter() - t0) * 1000, 1)
    t0 = time.perf_counter()
    hydrated = await _hydrate_search_catalog(query, timings)
    timings['hydrate'] = round((time.perf_counter() - t0) * 1000, 1)

    def slim(items, n=10):
        out = []
        for it in (items or [])[:n]:
            if not isinstance(it, dict):
                continue
            srcs = it.get('sources') if isinstance(it.get('sources'), dict) else {}
            out.append({'id': str(it.get('id') or ''), 'title': it.get('title', ''),
                        'year': it.get('year', ''), 'type': it.get('type', ''),
                        'kinopoiskId': str(it.get('kinopoiskId') or ''),
                        'sources': sorted(srcs.keys())})
        return out

    if local:
        path = ('local: в каталоге есть результаты — пользовательский поиск вернул бы их сразу, '
                'а источники обновились бы в фоне (cooldown 10 минут)')
    elif hydrated:
        path = ('sources: в каталоге ничего нет — поиск собрал результаты из источников, '
                'сохранил в каталог и вернул их')
    else:
        path = 'empty: ни каталог, ни источники ничего не дали'
    return {'query': query, 'normalized': normalize_title(query),
            'kp_from_cache': kp_cached is not None,
            'counts': {'local': len(local or []), 'from_sources': len(hydrated or [])},
            'timings_ms': timings, 'path': path,
            'local_preview': slim(local), 'final_preview': slim(hydrated if not local else local)}

@app.get("/api/admin/sources/check")
async def admin_sources_check(request: Request):
    """Живые проверки внешних источников. Kodik проверяется реальным
    поисковым запросом; TMDB — /configuration (квоту не тратит); хосты
    Кинопоиска — ping'ом без ключа (квоты не тратим, статус ключей
    отдельной сводкой)."""
    _require_admin(request)
    out: dict = {}

    async def measure(name, fn):
        t0 = time.perf_counter()
        try:
            ok, note = await fn()
        except Exception as exc:
            ok, note = False, str(exc)[:120]
        out[name] = {"ok": bool(ok), "latency_ms": round((time.perf_counter() - t0) * 1000, 1), "note": note}

    async def tmdb_fn():
        if not TMDB_API_KEY:
            return False, "ключ не задан"
        client = await _get_tmdb_http_client()
        r = await client.get("https://api.themoviedb.org/3/configuration", params={"api_key": TMDB_API_KEY})
        return r.status_code == 200, f"HTTP {r.status_code}"

    async def anilibria_fn():
        client = await _get_http_client()
        r = await client.get(f"{ANILIBERTY_BASE}/app/search/releases", params={"query": "a"})
        return r.status_code == 200, f"HTTP {r.status_code}"

    async def kodak_fn():
        parser = get_kodik_parser()
        if parser is None:
            return False, "парсер недоступен (anime_parsers_ru?)"
        res = await asyncio.to_thread(parser.search, title="test", include_material_data=False)
        return True, f"поиск выполнен ({len(res or [])} результатов)"

    async def api1_fn():
        client = await _get_http_client()
        r = await client.get(kpm.API1_BASE)
        return True, f"хост отвечает (HTTP {r.status_code})"

    async def api2_fn():
        client = await _get_http_client()
        r = await client.get(kpm.API2_BASE)
        return True, f"хост отвечает (HTTP {r.status_code})"

    await asyncio.gather(measure('tmdb', tmdb_fn), measure('anilibria', anilibria_fn),
                         measure('kodik', kodak_fn), measure('kinopoisk_api1', api1_fn),
                         measure('kinopoisk_api2', api2_fn))
    quotas = {}
    try:
        u = usage_status()
        for api in ("api1", "api2"):
            for pool in ("site", "builder"):
                g = (u.get(api) or {}).get(pool) or {}
                quotas[f"{api}/{pool}"] = {"keys": len(g.get("keys") or []),
                                           "remaining": g.get("total_remaining", 0)}
    except Exception:
        pass
    return {"results": out, "quotas": quotas}

# ==================== РАСШИРЕННЫЙ ОБЗОР ====================

_DASH_TTL = 60.0
_DASH_CACHE_TS = 0.0
_DASH_CACHE: dict | None = None


def _site_stats_sync() -> dict:
    """Лёгкая статистика из cache.db + счётчик неудачных входов из AC."""
    conn = sqlite3.connect(DB_PATH)
    try:
        users = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
        sessions = conn.execute('SELECT COUNT(*) FROM sessions WHERE expires_at > ?',
                                (time.time(),)).fetchone()[0]
        admin_sessions = conn.execute('SELECT COUNT(*) FROM admin_sessions WHERE expires_at > ?',
                                      (time.time(),)).fetchone()[0]
        cache_rows = conn.execute('SELECT COUNT(*) FROM cache').fetchone()[0]
        open_reports = conn.execute("SELECT COUNT(*) FROM reports WHERE status='open'").fetchone()[0]
        people = conn.execute('SELECT COUNT(*) FROM kp_staff').fetchone()[0]
        people_links = conn.execute('SELECT COUNT(*) FROM kp_person_films').fetchone()[0]
    finally:
        conn.close()
    failed = 0
    try:
        failed = AC.failed_logins_count(time.time() - 86400)
    except Exception:
        pass
    online = _online_count()
    return {'total': int(users), 'active_sessions': int(sessions),
            'admin_sessions': int(admin_sessions), 'cache_rows': int(cache_rows),
            'open_reports': int(open_reports),
            'failed_logins_24h': int(failed),
            'online_now': online,
            'people': int(people), 'people_links': int(people_links)}


def _file_mb(path: str) -> float:
    try:
        return round(os.path.getsize(path) / 1048576, 1)
    except OSError:
        return 0.0

def _record_growth_sync() -> None:
    """Раз в день фиксируем размер каталога — для графика роста в админке."""
    day = time.strftime('%Y-%m-%d')
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute('CREATE TABLE IF NOT EXISTS catalog_growth (day TEXT PRIMARY KEY, titles INTEGER)')
        if not conn.execute('SELECT 1 FROM catalog_growth WHERE day=?', (day,)).fetchone():
            conn.execute('INSERT INTO catalog_growth(day, titles) VALUES(?, ?)', (day, catalog_count()))
            conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


@app.get("/api/admin/catalog/growth")
async def admin_catalog_growth(request: Request, days: int = Query(60)):
    """История размера каталога по дням + текущее значение."""
    _require_admin(request)
    await asyncio.to_thread(_record_growth_sync)
    since = time.strftime('%Y-%m-%d', time.gmtime(time.time() - max(1, min(int(days), 365)) * 86400))
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute('SELECT day, titles FROM catalog_growth WHERE day >= ? ORDER BY day',
                            (since,)).fetchall()
    finally:
        conn.close()
    return {'points': [{'day': r[0], 'titles': int(r[1] or 0)} for r in rows],
            'current': catalog_count()}

@app.get("/api/admin/dashboard")
async def admin_dashboard(request: Request, force: bool = Query(False)):
    """Тяжёлая статистика для дашборда. Скан каталога — секунды на
    миллионной БД, поэтому результат кэшируется на 60с: поллинг каждые
    2.5с (как у лёгкого /api/admin/overview) здесь недопустим.
    force=1 пересчитывает немедленно (кнопка в админке)."""
    _require_admin(request)
    global _DASH_CACHE, _DASH_CACHE_TS
    now = time.time()
    if _DASH_CACHE and not force and now - _DASH_CACHE_TS < _DASH_TTL:
        return dict(_DASH_CACHE, cached=True)
    catalog = await asyncio.to_thread(catalog_dashboard_stats_sync)
    site = await asyncio.to_thread(_site_stats_sync)
    def _disk_free_gb(path: str) -> float:
        try:
            return round(shutil.disk_usage(path).free / 1073741824, 1)
        except Exception:
            return 0.0

    data = {
        'catalog': catalog,
        'db': {'catalog_db': CATALOG_DB_PATH, 'catalog_db_mb': _file_mb(CATALOG_DB_PATH),
               'cache_db': DB_PATH, 'cache_db_mb': _file_mb(DB_PATH),
               'disk_free_gb': _disk_free_gb(CATALOG_DB_PATH),
               'img_cache_mb': _file_mb(IMG_CACHE_DIR) if os.path.isdir(IMG_CACHE_DIR) else 0.0,
               'uploads_mb': _file_mb(UPLOAD_DIR) if os.path.isdir(UPLOAD_DIR) else 0.0},
        'users': site,
        'uptime_seconds': int(now - _START_TIME),
        'generated_at': now,
    }
    _DASH_CACHE = data
    _DASH_CACHE_TS = now
    return dict(data, cached=False)

@app.get(ADMIN_PATH, response_class=HTMLResponse)
def admin_page():
    try:
        with open("admin.html", "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-store, must-revalidate"})
    except OSError:
        return HTMLResponse("<h1>admin.html не найден рядом с main.py</h1>")


@app.post("/api/admin/login")
async def admin_login(request: Request, payload: dict):
    if not ADMIN_PASSWORD:
        raise HTTPException(403, "Админка отключена: задай admin.password в api_keys.json")
    ip = request.client.host if request.client else '?'
    if not secrets.compare_digest(str(payload.get("password", "")), ADMIN_PASSWORD):
        logging.warning(f"admin login: неверный пароль, ip={ip}")
        raise HTTPException(401, "Неверный пароль")
    # Случайный токен на КАЖДЫЙ вход — в БД лежит только его хэш (как у
    # обычных пользователей), а не статичный sha256(secret). Это значит:
    # утёкшая кука не даёт доступ вечно (есть expires_at) и её можно отозвать
    # логаутом (см. ниже), в отличие от прежней схемы.
    token = secrets.token_urlsafe(48)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO admin_sessions(token_hash, expires_at, created_at, ip) VALUES(?,?,?,?)",
                 (_session_hash(token), time.time() + ADMIN_SESSION_TTL, time.time(), ip))
    conn.commit(); conn.close()
    logging.info(f"admin login: успешный вход, ip={ip}")
    response = JSONResponse({"ok": True})
    response.set_cookie(ADMIN_COOKIE, token, max_age=ADMIN_SESSION_TTL, httponly=True, samesite=COOKIE_SAMESITE,
                        secure=COOKIE_SECURE, path="/")
    return response


@app.post("/api/admin/logout")
async def admin_logout(request: Request):
    token = request.cookies.get(ADMIN_COOKIE)
    if token:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM admin_sessions WHERE token_hash=?", (_session_hash(token),))
        conn.commit(); conn.close()
    response = JSONResponse({"ok": True})
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return response



@app.get("/api/admin/overview")
async def admin_overview(request: Request):
    _require_admin(request)
    return {"titles": catalog_count(), "catalog_db": CATALOG_DB_PATH,
            "usage": usage_status(), "builder": BUILDER.status(),
            "trigram_index": await asyncio.to_thread(trigram_index_stats)}


@app.post("/api/admin/builder/start")
async def admin_builder_start(request: Request, payload: dict):
    _require_admin(request)
    ok, msg = await BUILDER.start(str(payload.get("source", "")), payload.get("params") or {})
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "msg": msg}

@app.post("/api/admin/builder/auto-resume")
async def admin_builder_auto_resume(request: Request, payload: dict):
    _require_admin(request)
    BUILDER.set_auto_resume(bool(payload.get("enabled")))
    return {"ok": True, "auto_resume": BUILDER.auto_resume}

@app.post("/api/admin/builder/{action}")
async def admin_builder_action(request: Request, action: str):
    _require_admin(request)
    if action == "pause":
        ok = BUILDER.pause()
    elif action == "resume":
        ok = BUILDER.resume()
    elif action == "stop":
        ok = BUILDER.stop()
    else:
        raise HTTPException(404, "Нет такого действия")
    if not ok:
        raise HTTPException(400, f"Действие '{action}' сейчас недоступно (состояние: {BUILDER.state})")
    return {"ok": True, "state": BUILDER.state}

@app.post("/api/admin/title-details/clear")
async def admin_clear_title_details(request: Request, kp_id: str = Query('')):
    """Сбросить сохранённые детали тайтла (или все) — при следующем открытии
    данные запросятся у КП заново. Чистит И состав (kp_title_staff):
    иначе «один уцелевший актёр» блокировал пересборку навсегда."""
    _require_admin(request)
    conn = sqlite3.connect(DB_PATH)
    try:
        if kp_id:
            cur = conn.execute("DELETE FROM kp_title_details WHERE kp_id=?", (str(kp_id),))
            cur2 = conn.execute("DELETE FROM kp_title_staff WHERE kp_id=?", (str(kp_id),))
        else:
            cur = conn.execute("DELETE FROM kp_title_details")
            cur2 = conn.execute("DELETE FROM kp_title_staff")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "deleted": max(0, cur.rowcount or 0),
            "staff_deleted": max(0, cur2.rowcount or 0)}

# ==================== HTTP КЛИЕНТЫ / ПРОКСИ ====================
HTTP_CLIENT: httpx.AsyncClient | None = None
TMDB_HTTP_CLIENT: httpx.AsyncClient | None = None


async def _get_http_client():
    global HTTP_CLIENT
    if HTTP_CLIENT is None:
        HTTP_CLIENT = httpx.AsyncClient(timeout=15.0, follow_redirects=True)
    return HTTP_CLIENT


async def _get_tmdb_http_client():
    global TMDB_HTTP_CLIENT
    if TMDB_HTTP_CLIENT is None:
        TMDB_HTTP_CLIENT = httpx.AsyncClient(timeout=10.0, proxy=TMDB_PROXY)
    return TMDB_HTTP_CLIENT


ALLOWED_IMAGE_HOSTS = {
    "image.tmdb.org", "kinopoiskapiunofficial.tech", "avatars.mds.yandex.net",
    "st.kp.yandex.net", "aniliberty.top", "i.kodikres.com", "static.kodik.biz", "thumb.kodik.biz",
    "shikimori.one", "shikimori.me",
}


IMG_CACHE_DIR = os.path.join(os.path.dirname(DB_PATH), 'img_cache')
os.makedirs(IMG_CACHE_DIR, exist_ok=True)

# Ограничение одновременных загрузок с апстримов: страница задаёт до ~70
# постеров сразу, без лимита узкие хосты (TMDB через прокси) отвечают 502
# и картинки навсегда остаются заглушками. Лимит per-хост — медленный
# хост не блокирует картинки остальных.
_IMG_FETCH_SEMS: dict[str, asyncio.Semaphore] = {}
_IMG_INFLIGHT: dict[str, dict] = {}


def _img_sem(host: str) -> asyncio.Semaphore:
    sem = _IMG_FETCH_SEMS.get(host)
    if sem is None:
        sem = asyncio.Semaphore(6)
        _IMG_FETCH_SEMS[host] = sem
    return sem


async def _img_fetch_upstream(client, url: str) -> tuple[bytes, str]:
    """Загрузка картинки с одной повторной попыткой (кроме честных 4xx)."""
    last: Exception | None = None
    for attempt in range(2):
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.content, resp.headers.get("content-type", "image/jpeg")
        except httpx.HTTPStatusError as e:
            if 400 <= e.response.status_code < 500:
                raise
            last = e
        except Exception as e:
            last = e
        if attempt == 0:
            await asyncio.sleep(0.7)   # вероятный burst/rate-limit upstream
    raise last if last else RuntimeError("img fetch failed")


def _img_cache_response(cache_path: str, cache_key: str) -> Response:
    with open(cache_path, 'rb') as f:
        return Response(content=f.read(), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})


async def _fetch_image_response(url: str) -> Response:
    try:
        parsed = httpx.URL(url)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid url")
    if parsed.scheme not in ("http", "https") or parsed.host not in ALLOWED_IMAGE_HOSTS:
        raise HTTPException(status_code=400, detail="Host not allowed")

    # Дисковый кэш: хэш URL = имя файла, живёт 7 дней
    cache_key = hashlib.sha256(url.encode()).hexdigest()
    cache_path = os.path.join(IMG_CACHE_DIR, cache_key)
    if os.path.isfile(cache_path) and time.time() - os.path.getmtime(cache_path) < 7 * 86400:
        return _img_cache_response(cache_path, cache_key)

    # Single-flight: одинаковые URL не ходят в апстрим параллельно —
    # ждущие читают результат первого запроса
    holder = _IMG_INFLIGHT.get(cache_key)
    if holder is not None:
        try:
            content, ctype = await holder['fut']
            return Response(content=content, media_type=ctype,
                            headers={"Cache-Control": "public, max-age=604800"})
        except Exception:
            raise HTTPException(status_code=502, detail="Upstream image fetch failed")

    holder = {'fut': asyncio.get_running_loop().create_future()}
    _IMG_INFLIGHT[cache_key] = holder
    try:
        client = await _get_tmdb_http_client() if parsed.host == "image.tmdb.org" else await _get_http_client()
        async with _img_sem(parsed.host):
            content, ctype = await _img_fetch_upstream(client, url)
        try:
            with open(cache_path, 'wb') as f:
                f.write(content)
        except Exception:
            pass
        if not holder['fut'].done():
            holder['fut'].set_result((content, ctype))
        return Response(content=content, media_type=ctype,
                        headers={"Cache-Control": "public, max-age=604800"})
    except Exception as e:
        if not holder['fut'].done():
            holder['fut'].set_exception(e)
        # consume, чтобы лог не засорялся «exception was never retrieved»
        holder['fut'].exception()
        logger.warning(f"[img-proxy] failed to fetch {url}: {e}")
        raise HTTPException(status_code=502, detail="Upstream image fetch failed")
    finally:
        _IMG_INFLIGHT.pop(cache_key, None)


@app.get("/api/img")
async def image_proxy(url: str = Query(...)):
    return await _fetch_image_response(url)


@app.get("/og-img")
async def og_image_proxy(url: str = Query(...)):
    """Публичный прокси постеров ТОЛЬКО для краулеров соцсетей
    (Telegram/Discord) — тот же белый список хостов, что у /api/img, но
    exempt от шлюза: боты не умеют логиниться, без этого og:image
    всегда был бы пустым в закрытом режиме."""
    return await _fetch_image_response(url)


# ==================== ИСТОЧНИКИ ПОИСКА ====================
KODIK_TYPE_LABELS = {
    'movie': 'Фильм', 'foreign-movie': 'Фильм', 'russian-movie': 'Фильм', 'multi-part-film': 'Фильм',
    'serial': 'Сериал', 'foreign-serial': 'Сериал', 'russian-serial': 'Сериал',
    'documentary-serial': 'Сериал', 'cartoon-serial': 'Мультсериал',
    'soviet-cartoon': 'Мультфильм', 'foreign-cartoon': 'Мультфильм', 'russian-cartoon': 'Мультфильм',
    'anime': 'Аниме', 'anime-serial': 'Аниме',
}


def _kodik_quality_score(it: dict) -> int:
    md = it.get('material_data') or {}
    tr = it.get('translation') or {}
    s = 0
    if tr.get('type') == 'voice':
        s += 5
    s += min(int(it.get('last_season') or 0), 25)
    s += min(int(it.get('episodes_count') or 0) // 10, 25)
    if md.get('poster_url'):
        s += 3
    if md.get('description'):
        s += 3
    if it.get('kinopoisk_id'):
        s += 2
    if it.get('imdb_id'):
        s += 1
    return s


async def search_kodik(q: str):
    parser = get_kodik_parser()
    if parser is None:
        return []
    try:
        results_raw = await asyncio.to_thread(parser.search, title=q, include_material_data=True) or []

        def ident_of(it):
            if it.get('kinopoisk_id'):
                return f'kp:{it["kinopoisk_id"]}'
            if it.get('imdb_id'):
                return f'imdb:{it["imdb_id"]}'
            if it.get('shikimori_id'):
                return f'shiki:{it["shikimori_id"]}'
            return f"title:{normalize_title(str(it.get('title') or ''))}:{str(it.get('year') or '')}:{str(it.get('type') or '')}"

        grouped: dict[str, dict] = {}
        order: list[str] = []
        for it in results_raw:
            k = ident_of(it)
            if k not in grouped:
                order.append(k); grouped[k] = it
            elif _kodik_quality_score(it) > _kodik_quality_score(grouped[k]):
                grouped[k] = it

        results = []
        for k in order:
            item = grouped[k]
            md = item.get('material_data') or {}
            raw_type = str(item.get('type') or '')
            results.append({
                "title": item.get("title", ""),
                "year": str(item.get("year", "")) if item.get("year") else "",
                "type": KODIK_TYPE_LABELS.get(raw_type.lower(), raw_type),
                "poster": md.get("poster_url") or ((item.get("screenshots") or [""])[0]),
                "description": md.get("description") or md.get("anime_description") or "",
                "genres": [g.get("name") if isinstance(g, dict) else g
                           for g in (md.get("genres") or md.get("all_genres") or [])],
                "kodikLink": item.get("link", ""),
                "kodikId": str(item.get("id", "")),
                "kodikIdType": "kodik",
                "imdbId": str(item.get("imdb_id", "")) if item.get("imdb_id") else "",
                "kinopoiskId": str(item.get("kinopoisk_id", "")) if item.get("kinopoisk_id") else "",
                "rating_kp": md.get("kinopoisk_rating"),
                "rating_imdb": md.get("imdb_rating"),
                "source": "kodik",
            })
        return results
    except Exception as e:
        logger.error(f"Kodik error: {e}")
        return []


async def search_anilibria(q: str):
    client = await _get_http_client()
    try:
        resp = await client.get(f"{ANILIBERTY_BASE}/app/search/releases", params={"query": q})
        if resp.status_code != 200:
            return []
        data = resp.json()
        items = data if isinstance(data, list) else data.get("data", [])
        results = []
        for item in items:
            name = item.get("name") or {}
            poster = ""
            if item.get("poster"):
                poster = item["poster"].get("preview") or ""
                if poster and not poster.startswith("http"):
                    poster = "https://aniliberty.top" + poster
            results.append({
                "title": name.get("main", ""),
                "year": str(item.get("year", "")) if item.get("year") else "",
                "type": (item.get("type") or {}).get("description", "Аниме"),
                "poster": poster,
                "description": item.get("description", ""),
                "genres": [g.get("name", "") for g in (item.get("genres") or [])],
                "anilibriaAlias": item.get("alias", ""),
                "anilibriaId": item.get("id", ""),
                "source": "anilibria",
            })
        return results
    except Exception as e:
        logger.error(f"Anilibria error: {e}")
        return []

# ==================== ГЛАВНАЯ ====================
async def _tmdb_get(path: str, params: dict | None = None):
    if not TMDB_API_KEY:
        return None
    base_params = {"api_key": TMDB_API_KEY, "language": "ru-RU", "include_adult": False}
    if params:
        base_params.update(params)
    client = await _get_tmdb_http_client()
    for attempt in range(3):
        try:
            resp = await client.get(f"https://api.themoviedb.org/3{path}", params=base_params)
            if resp.status_code == 200:
                return resp.json()
            logger.warning(f"TMDB home {path} status={resp.status_code}")
            return None
        except (httpx.TransportError, httpx.TimeoutException) as e:
            if attempt < 2:
                await asyncio.sleep(0.25 * (attempt + 1))
            else:
                logger.warning(f"TMDB home {path} failed: {e}")
        except Exception as e:
            logger.error(f"TMDB home {path} error: {e}")
            return None
    return None


def _tmdb_home_item(item: dict, forced_type: str = "") -> dict | None:
    media_type = forced_type or item.get("media_type")
    if media_type not in ("movie", "tv"):
        return None
    title = item.get("title") or item.get("name") or item.get("original_title") or item.get("original_name") or ""
    if not title:
        return None
    year = (item.get("release_date") or item.get("first_air_date") or "")[:4]
    poster = f"https://image.tmdb.org/t/p/w500{item['poster_path']}" if item.get("poster_path") else ""
    backdrop = f"https://image.tmdb.org/t/p/w1280{item['backdrop_path']}" if item.get("backdrop_path") else ""
    genre_map = TMDB_TV_GENRES if media_type == "tv" else TMDB_MOVIE_GENRES
    genres = [genre_map[g] for g in (item.get("genre_ids") or []) if g in genre_map]
    return {
        "title": title,
        "original_title": item.get("original_title") or item.get("original_name") or "",
        "year": year,
        "type": "Сериал" if media_type == "tv" else "Фильм",
        "poster": poster, "cover": backdrop,
        "description": item.get("overview") or "",
        "genres": genres,
        "tmdbId": item.get("id"), "imdbId": "", "kinopoiskId": "",
        "rating_tmdb": item.get("vote_average"),
        "vote_count_tmdb": item.get("vote_count", 0),
        "sources": {"tmdb": True, "kinobox": True},
    }


async def _tmdb_home_list(path: str, forced_type: str = "", params: dict | None = None, limit: int = 12):
    data = await _tmdb_get(path, params)
    if not data:
        return []
    result, seen = [], set()
    for raw in data.get("results", []):
        item = _tmdb_home_item(raw, forced_type)
        if not item:
            continue
        key = f"{item.get('tmdbId')}|{item.get('type')}"
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
        if len(result) >= limit:
            break
    return result

async def _tmdb_external_ids(tmdb_id, media_type: str) -> dict:
    """Внешние id карточки TMDB: imdb_id (и kinopoisk_id — TMDB отдаёт его
    не для всех тайтлов, но когда отдаёт — берём сразу, это готовый якорь
    для плееров). Запросы к /external_ids не лимитируются по дням."""
    if not TMDB_API_KEY or not tmdb_id:
        return {}
    t = media_type if media_type in ('movie', 'tv') else 'movie'
    data = await _tmdb_get(f"/{t}/{tmdb_id}/external_ids")
    return data if isinstance(data, dict) else {}


def _stamp_kp(item: dict, kp_id: str) -> None:
    item['kinopoiskId'] = kp_id
    srcs = item.get('sources') if isinstance(item.get('sources'), dict) else {}
    srcs['kinobox'] = {'kinopoiskId': kp_id}
    item['sources'] = srcs


async def _bridge_home_tmdb(result: dict) -> None:
    """IMDb-мост для главной: TMDB-карточкам без kinopoiskId ищем запись
    в каталоге. Порядок: (а) по tmdb_id — бесплатно, ловит тайтлы, которые
    уже открывали/искали; (б) по kinopoisk_id из /external_ids; (в) по
    imdb_id из /external_ids. Найденный id проставляется карточке — она
    открывается по /film|series/<id>/ и её плеер работает мгновенно.
    Тайтлы НЕ объединяем по названию — только по точным внешним id."""
    todo = [it for lst in result.values() for it in (lst or [])
            if isinstance(it, dict) and it.get('tmdbId') and not it.get('kinopoiskId')]
    if not todo:
        return
    sem = asyncio.Semaphore(8)

    async def bridge_one(it: dict) -> None:
        # (а) tmdb_id — сверяем тип, чтобы не склеить фильм с сериалом
        # (у TMDB id кино и тв — разные пространства номеров)
        try:
            rec = await asyncio.to_thread(catalog_get_by_field, 'tmdb_id', str(it['tmdbId']))
        except Exception:
            rec = None
        if rec and rec.get('kinopoiskId'):
            # категория по типу И жанрам (в каталоге аниме теперь «Аниме»,
            # у TMDB тот же тайтл — «мультфильм»: считаем их совместимыми)
            rec_t, it_t = coarse_type(rec), coarse_type(it)
            if rec_t == 'other' or it_t == 'other' or rec_t == it_t \
                    or {rec_t, it_t} <= {'anime', 'cartoon'}:
                _stamp_kp(it, str(rec['kinopoiskId']))
                return
        # (б)+(в) external_ids
        t = 'tv' if 'сериал' in str(it.get('type', '')).lower() else 'movie'
        try:
            async with sem:
                ext = await _tmdb_external_ids(it['tmdbId'], t)
        except Exception:
            return
        kp = str(ext.get('kinopoisk_id') or '')
        if kp.isdigit():
            _stamp_kp(it, kp)
            return
        imdb = str(ext.get('imdb_id') or '')
        if not imdb:
            return
        it['imdbId'] = imdb
        try:
            rec = await asyncio.to_thread(catalog_get_by_field, 'imdb_id', imdb)
        except Exception:
            rec = None
        if rec and rec.get('kinopoiskId'):
            _stamp_kp(it, str(rec['kinopoiskId']))

    await asyncio.gather(*(bridge_one(it) for it in todo))
    # найденные соответствия пишем обратно в каталог: у КП-записи появится
    # tmdb_id — следующие сборки главной найдут её по шагу (а), бесплатно
    stamped = [dict(it) for it in todo if it.get('kinopoiskId')]
    if stamped:
        try:
            await catalog_upsert(stamped)
        except Exception as exc:
            logger.warning("[home] bridge upsert failed: %s", exc)

# ==================== ГЛАВНАЯ: подборки только по Кинопоиску ====================
# TMDB остаётся поставщиком кандидатов, но в подборки попадают лишь тайтлы
# с kinopoiskId (плееры работают по нему). Экономия квоты КП:
#   1) каталог по tmdb_id / imdb_id — бесплатно (мост _bridge_home_tmdb);
#   2) external_ids TMDB сам отдаёт kinopoisk_id — бесплатно;
#   3) поиск КП по imdb-id — только для оставшихся, раз в пересборку кэша;
#   4) «нет на КП» запоминаем на неделю — повторно не спрашиваем;
#   5) найденное пишем в каталог — завтра эти тайтлы находятся бесплатно.
HOME_LIST_FETCH_LIMIT = 24   # берём с запасом: после фильтра останется ~12
HOME_LIST_FINAL_LIMIT = 12
HOME_KP_NEG_TTL = 7 * 86400  # негативный кэш «на КП нет», сек


async def _kp_lookup_by_imdb(imdb_id: str) -> str:
    """kinopoiskId по imdb_id: каталог → поиск КП → негативный кэш."""
    imdb_id = (imdb_id or '').strip()
    if not imdb_id.lower().startswith('tt'):
        return ''
    try:
        rec = await asyncio.to_thread(catalog_get_by_field, 'imdb_id', imdb_id)
    except Exception:
        rec = None
    if rec and rec.get('kinopoiskId'):
        return str(rec['kinopoiskId'])
    neg_key = f"home_kp_neg_{imdb_id}"
    if get_cache_kp(neg_key, HOME_KP_NEG_TTL) is not None:
        return ''
    try:
        results = await kp_provider.search(imdb_id, limit=5)
    except Exception as exc:
        logger.warning("[home] поиск КП по %s не удался: %s", imdb_id, exc)
        return ''
    for x in (results or []):
        if isinstance(x, dict) and str(x.get('imdbId') or '').lower() == imdb_id.lower() \
                and str(x.get('kinopoiskId') or '').isdigit():
            return str(x['kinopoiskId'])
    set_cache_kp(neg_key, True)
    return ''


async def _filter_home_by_kp(result: dict) -> None:
    """Выкидывает из подборок главной тайтлы без kinopoiskId. Вызывается
    после _bridge_home_tmdb: у части карточек id уже проставлен бесплатно,
    остальным с imdbId ищем kp_id поиском КП."""
    todo = [it for lst in result.values() for it in (lst or [])
            if isinstance(it, dict) and not it.get('kinopoiskId')
            and str(it.get('imdbId') or '').lower().startswith('tt')]
    if todo:
        budget = max(0, int(setting('home_kp_lookups')))
        sem = asyncio.Semaphore(4)
        spent = {'n': 0}

        async def lookup(it: dict) -> None:
            # Бюджет исчерпан — тайтл не попадёт в подборки в этот раз,
            # но НЕ негативится: следующая пересборка попробует снова
            if spent['n'] >= budget:
                return
            spent['n'] += 1
            async with sem:
                kp = await _kp_lookup_by_imdb(str(it['imdbId']))
            if kp.isdigit():
                _stamp_kp(it, kp)

        await asyncio.gather(*(lookup(it) for it in todo))
        stamped = [dict(it) for it in todo if it.get('kinopoiskId')]
        if stamped:
            try:
                await catalog_upsert(stamped)
            except Exception as exc:
                logger.warning("[home] filter upsert failed: %s", exc)
    for key, lst in result.items():
        if isinstance(lst, list):
            result[key] = [it for it in lst
                           if isinstance(it, dict) and it.get('kinopoiskId')][:HOME_LIST_FINAL_LIMIT]


# ==================== АНИЛИБЕРТИ: РАСПИСАНИЕ (НЕДЕЛЯ) ====================
_ANI_DAY_EN = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
               "friday": 4, "saturday": 5, "sunday": 6}
_ANI_DAY_RU = {"понедельник": 0, "вторник": 1, "среда": 2, "четверг": 3,
               "пятница": 4, "суббота": 5, "воскресенье": 6}
_WEEK_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_WEEK_LABELS = ["Понедельник", "Вторник", "Среда", "Четверг",
                "Пятница", "Суббота", "Воскресенье"]


def _ani_day_index(obj):
    """День недели (0=Пн … 6=Вс) из любого представления AniLiberty:
    строка ('monday'/'понедельник'), объект {value|description|id} или число (ISO: 1=Пн)."""
    if isinstance(obj, dict):
        for k in ("value", "code", "key", "slug"):
            v = str(obj.get(k) or "").strip().lower()
            if v in _ANI_DAY_EN:
                return _ANI_DAY_EN[v]
        d = str(obj.get("description") or obj.get("name") or "").strip().lower()
        if d in _ANI_DAY_RU:
            return _ANI_DAY_RU[d]
        i = obj.get("id")
        if isinstance(i, int) and 1 <= i <= 7:
            return i - 1
    elif isinstance(obj, str):
        v = obj.strip().lower()
        if v in _ANI_DAY_EN:
            return _ANI_DAY_EN[v]
        if v in _ANI_DAY_RU:
            return _ANI_DAY_RU[v]
    elif isinstance(obj, int) and 1 <= obj <= 7:
        return obj - 1
    return None


def _ani_time_of(*candidates):
    """'18:30' из любого вида: '18:30', '18:30:00', '2025-06-13T18:30:00Z'."""
    for c in candidates:
        if not c:
            continue
        s = str(c).strip()
        m = re.match(r"^(\d{1,2}:\d{2})", s)
        if m:
            return m.group(1)
        m = re.search(r"T(\d{2}:\d{2})", s)
        if m:
            return m.group(1)
    return ""


def _ani_row_to_item(row):
    """Строка расписания AniLiberty → карточка для фронтенда."""
    if not isinstance(row, dict):
        return None
    item = row.get("release") if isinstance(row.get("release"), dict) else row
    name = item.get("name") or {}
    title = name.get("main") or name.get("english") or name.get("alternative") or ""
    if not title:
        return None
    poster_obj = item.get("poster") or {}
    poster = poster_obj.get("preview") or poster_obj.get("src") or ""
    if poster and not poster.startswith("http"):
        poster = "https://aniliberty.top" + poster
    pub_ep = row.get("published_release_episode") or {}
    mal = item.get("mal") or {}
    return {
        "title": title,
        "original_title": name.get("english") or "",
        "year": str(item.get("year") or ""),
        "type": "Аниме",
        "poster": poster,
        "description": (item.get("description") or "")[:200],
        "genres": [g.get("name") for g in (item.get("genres") or [])
                   if isinstance(g, dict) and g.get("name")],
        "tmdbId": "", "imdbId": "", "kinopoiskId": "",
        "sources": {"anilibria": {"alias": name.get("alias", ""), "id": item.get("id", "")},
                    "kinobox": True},
        "episode": pub_ep.get("ordinal") if isinstance(pub_ep, dict) else None,
        "next_episode": row.get("next_release_episode_number"),
        "is_ongoing": bool(item.get("is_ongoing")),
        "publish_day": (item.get("publish_day") or {}).get("description") or "",
        "publish_time": _ani_time_of(row.get("publish_time"),
                                     pub_ep.get("publish_time") if isinstance(pub_ep, dict) else None,
                                     row.get("next_release_episode_at"),
                                     item.get("publish_time")),
        "rating_mal": mal.get("rating"),
        "episodes_total": item.get("episodes_total"),
    }


def _ani_group_week(data):
    """Ответ /anime/schedule/week → {день(0=Пн..6=Вс): [строки]}.
    Понимает: словарь по ключам дней, {days|items: [...]}, список
    обёрток дня или плоский список строк с publish_day внутри."""
    if isinstance(data, dict):
        grouped = {}
        for key, val in data.items():
            idx = _ani_day_index(key)
            if idx is None:
                continue
            if isinstance(val, list):
                grouped[idx] = val
            elif isinstance(val, dict):
                for rk in ("items", "releases", "schedule", "schedule_items", "rows"):
                    if isinstance(val.get(rk), list):
                        grouped[idx] = val[rk]
                        break
        if grouped:
            return grouped
        for list_key in ("days", "items", "data", "releases", "schedule", "week"):
            lst = data.get(list_key)
            if isinstance(lst, list):
                res = _ani_group_week(lst)
                if res:
                    return res
        return None
    if isinstance(data, list):
        grouped = {}
        for entry in data:
            if not isinstance(entry, dict):
                continue
            day = _ani_day_index(entry.get("day_of_week") or entry.get("day")
                                 or entry.get("weekday"))
            rows = None
            for rk in ("items", "releases", "schedule", "schedule_items", "rows"):
                if isinstance(entry.get(rk), list):
                    rows = entry[rk]
                    break
            if day is not None and rows is not None:
                grouped.setdefault(day, []).extend(rows)
                continue
            # сама строка расписания: день внутри релиза
            rel = entry.get("release") if isinstance(entry.get("release"), dict) else entry
            day = _ani_day_index(entry.get("day_of_week") or entry.get("day")
                                 or rel.get("publish_day") or rel.get("day_of_week"))
            if day is not None:
                grouped.setdefault(day, []).append(entry)
        return grouped or None
    return None


async def _aniliberty_schedule() -> dict:
    """Расписание AniLiberty: неделя Пн–Вс из /anime/schedule/week,
    запасной путь — /anime/schedule/now (вчера/сегодня/завтра).
    Формат: {"days": [{key,label,date,isToday,items}]} + старые ключи."""
    try:
        client = await _get_http_client()
        resp = await client.get(f"{ANILIBERTY_BASE}/anime/schedule/week")
        grouped = _ani_group_week(resp.json()) if resp.status_code == 200 else None
        if resp.status_code != 200:
            logger.warning("[schedule] /week HTTP %s — откат на /now", resp.status_code)
    except Exception as e:
        logger.warning(f"AniLiberty week schedule failed: {e}")
        grouped = None

    if grouped and any(grouped.values()):
        today = datetime.date.today()
        monday = today - datetime.timedelta(days=today.weekday())
        days = []
        for idx in range(7):
            d = monday + datetime.timedelta(days=idx)
            rows = grouped.get(idx) or []
            days.append({
                "key": _WEEK_KEYS[idx],
                "label": _WEEK_LABELS[idx],
                "date": d.isoformat(),
                "isToday": d == today,
                "items": [x for x in (_ani_row_to_item(r) for r in rows) if x],
            })
        def by_date(offset):
            target = (today + datetime.timedelta(days=offset)).isoformat()
            return next((d["items"] for d in days if d["date"] == target), [])
        return {
            "days": days,
            "yesterday": by_date(-1),
            "today": days[today.weekday()]["items"],
            "tomorrow": by_date(1),
        }
    return await _aniliberty_schedule_now()


async def _aniliberty_schedule_now() -> dict:
    """Запасной формат: /anime/schedule/now (вчера/сегодня/завтра)."""
    empty = {"days": [], "yesterday": [], "today": [], "tomorrow": []}
    try:
        client = await _get_http_client()
        resp = await client.get(f"{ANILIBERTY_BASE}/anime/schedule/now")
        if resp.status_code != 200:
            return empty
        data = resp.json()
        if not isinstance(data, dict):
            return empty
    except Exception as e:
        logger.warning(f"AniLiberty schedule failed: {e}")
        return empty
    today = datetime.date.today()
    parts = (("yesterday", "Вчера", -1), ("today", "Сегодня", 0), ("tomorrow", "Завтра", 1))
    out = {"days": []}
    for key, label, offset in parts:
        items = [x for x in (_ani_row_to_item(r) for r in (data.get(key) or [])) if x]
        out[key] = items
        out["days"].append({
            "key": key, "label": label,
            "date": (today + datetime.timedelta(days=offset)).isoformat(),
            "isToday": offset == 0, "items": items,
        })
    return out


# Пересборка главной под локом: не даём параллельных сборок
# (запрос пользователя + фоновое обновление могут прийти одновременно)
HOME_REBUILD_LOCK = asyncio.Lock()


async def _rebuild_home_cache() -> dict:
    """Пересборка главной: TMDB-кандидаты (с запасом) → бесплатный мост
    (каталог по tmdb/imdb + kinopoisk_id из external_ids) → добор недостающих
    kinopoiskId поиском КП в пределах бюджета → фильтрация по КП."""
    cache_key = "home_v5"
    # под локом могли собраться вдвоём — если свежий кэш уже появился, выходим
    fresh = get_cache_kp(cache_key, setting('home_cache_ttl_min') * 60)
    if isinstance(fresh, dict) and any(isinstance(v, list) and v for v in fresh.values()):
        return fresh
    today = time.strftime("%Y-%m-%d")
    month_ago = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
    result = None
    for attempt in range(3):
        trending, popular_movies, top_movies, new_movies, popular_tv, top_tv, = await asyncio.gather(
            _tmdb_home_list("/trending/all/week", limit=HOME_LIST_FETCH_LIMIT),
            _tmdb_home_list("/movie/popular", "movie", limit=HOME_LIST_FETCH_LIMIT),
            _tmdb_home_list("/movie/top_rated", "movie", limit=HOME_LIST_FETCH_LIMIT),
            _tmdb_home_list("/discover/movie", "movie", {
                "sort_by": "popularity.desc",
                "primary_release_date.gte": month_ago,
                "primary_release_date.lte": today,
                "vote_count.gte": 20,
            }, limit=HOME_LIST_FETCH_LIMIT),
            _tmdb_home_list("/tv/popular", "tv", limit=HOME_LIST_FETCH_LIMIT),
            _tmdb_home_list("/tv/top_rated", "tv", limit=HOME_LIST_FETCH_LIMIT),
            return_exceptions=True,
        )

        def safe(value):
            return value if isinstance(value, list) else []

        result = {
            "trending": safe(trending), "popular": safe(popular_movies),
            "topRated": safe(top_movies), "newReleases": safe(new_movies),
            "series": safe(popular_tv), "topSeries": safe(top_tv),
            "anime": await asyncio.to_thread(_catalog_anime_sync, 'pop'),
        }
        if any(result.values()):
            # IMDb-мост до записи в кэш: бесплатные id (каталог, external_ids)
            try:
                await _bridge_home_tmdb(result)
            except Exception as exc:
                logger.warning("[home] IMDb-мост не сработал (не критично): %s", exc)
            # фильтрация по Кинопоиску (бюджет запросов — home_kp_lookups)
            backup = {k: list(v) for k, v in result.items() if isinstance(v, list)}
            try:
                await _filter_home_by_kp(result)
            except Exception as exc:
                logger.warning("[home] фильтр по Кинопоиску не сработал: %s", exc)
            if backup and not any(isinstance(v, list) and v for v in result.values()):
                # фильтр выкинул всё (КП/сеть лежат?) — лучше подборки без
                # фильтра, чем пустая главная
                logger.warning("[home] фильтр очистил все подборки — отдаю без фильтра")
                result = backup
            set_cache_kp(cache_key, result)
            return result
        if attempt < 2:
            await asyncio.sleep(0.35 * (attempt + 1))
    return result or {"trending": [], "popular": [], "topRated": [], "newReleases": [],
                      "series": [], "topSeries": []}


async def _rebuild_home_task() -> dict:
    """Пересборка под локом + защита от падения фоновой задачи."""
    async with HOME_REBUILD_LOCK:
        try:
            return await _rebuild_home_cache()
        except Exception as exc:
            logger.error("[home] пересборка упала: %s", exc)
            return {}


@app.get("/api/home")
async def home_data():
    cache_key = "home_v5"
    cached = get_cache_kp(cache_key, setting('home_cache_ttl_min') * 60)
    if isinstance(cached, dict) and any(isinstance(v, list) and v for v in cached.values()):
        return cached
    # Кэш протух, но существует: отдаём СТАРЫЙ сразу, новую сборку делаем
    # в фоне (stale-while-revalidate) — пользователь не ждёт пересборку
    stale = get_cache_kp(cache_key, 14 * 86400)
    if isinstance(stale, dict) and any(isinstance(v, list) and v for v in stale.values()):
        if not HOME_REBUILD_LOCK.locked():
            asyncio.create_task(_rebuild_home_task())
        return stale
    # Кэша нет совсем (самый первый запуск) — собираем сейчас;
    # время ограничено бюджетом home_kp_lookups
    return await _rebuild_home_task()

def _catalog_anime_sync(sort: str, limit: int = 12) -> list[dict]:
    try:
        return catalog_admin_list_sync('', 'anime', 0, 0, False, 1, limit,
                                       0.0, True, '', sort).get('items') or []
    except Exception:
        return []

@app.get("/api/anime/home")
async def anime_home():
    """Раздел «Аниме»: подборки из каталога + расписание AniLiberty."""
    cache_key = "anime_home_v2"
    cached = get_cache_kp(cache_key, setting('home_cache_ttl_min') * 60)
    if isinstance(cached, dict) and any(isinstance(v, list) and v for v in cached.values()):
        return cached

    def catalog_anime(sort: str, limit: int = 12) -> list[dict]:
        try:
            return catalog_admin_list_sync('', 'anime', 0, 0, False, 1, limit,
                                           0.0, True, '', sort).get('items') or []
        except Exception:
            return []

    popular, top, fresh, schedule = await asyncio.gather(
        asyncio.to_thread(catalog_anime, 'pop'),
        asyncio.to_thread(catalog_anime, 'rating'),
        asyncio.to_thread(catalog_anime, 'fresh'),
        _aniliberty_schedule(),
        return_exceptions=True,
    )

    def safe(v):
        return v if isinstance(v, list) else []

    if not isinstance(schedule, dict):
        schedule = {"yesterday": [], "today": [], "tomorrow": []}
    schedule = {k: safe(v) for k, v in schedule.items()}
    result = {
        "airing": schedule.get("today", [])[:12],
        "popular": safe(popular),
        "top": safe(top),
        "fresh": safe(fresh),
        "schedule": schedule,
    }
    if any((result["airing"], result["popular"], result["top"], result["fresh"])):
        set_cache_kp(cache_key, result)
    return result

# ==================== ГЛОБАЛЬНЫЙ ПОИСК ====================
SOURCE_PRIORITY = {"kinopoisk": 50, "kodik": 30, "anilibria": 20}

SEARCH_REFRESH_TASKS: set[str] = set()
SEARCH_REFRESH_LOCK = asyncio.Lock()
SEARCH_REFRESH_COOLDOWN = 60 * 10
_LAST_REFRESH: dict[str, float] = {}

KP_SEARCH_TTL_FULL = 60 * 60 * 24 * 7



def _year_value(value):
    try:
        return int(str(value)[:4]) if value else None
    except (TypeError, ValueError):
        return None


def _years_compatible(a, b):
    ya, yb = _year_value(a), _year_value(b)
    if ya is None or yb is None:
        return True
    return abs(ya - yb) <= 1


def item_category(item: dict) -> str:
    y = _year_value(item.get("year"))
    decade = (y // 10) * 10 if y else 0
    return f"{decade}|{coarse_type(item)}"


def _item_identity_ids(item):
    ids = []
    for field in ("imdbId", "tmdbId", "kinopoiskId"):
        value = item.get(field)
        if value:
            ids.append((field, str(value).lower()))
    return ids


def _title_relevance(query, item):
    from difflib import SequenceMatcher
    q = normalize_title(query)
    if not q:
        return 0
    names = []
    for field in ("title", "original_title"):
        value = normalize_title(item.get(field, ""))
        if value and value not in names:
            names.append(value)
    best = 0
    for name in names:
        if name == q:
            score = 1000
        elif name.startswith(q):
            score = 880
        elif q in name:
            score = 760
        elif name in q:
            score = 650
        else:
            ratio = SequenceMatcher(None, q, name).ratio()
            score = int(ratio * 600) if ratio >= 0.45 else 0
        best = max(best, score)
    return best


def _find_merge_entry(merged, item):
    ids = set(_item_identity_ids(item))
    if ids:
        category = item_category(item)
        for key, entry in merged.items():
            if ids & set(_item_identity_ids(entry)):
                if entry.get("_category") == category and _years_compatible(item.get("year"), entry.get("year")):
                    return key

    q_names = {n for n in (
        normalize_title(item.get("title", "")), normalize_title(item.get("original_title", "")),
        *(normalize_title(x) for x in (item.get("alternative_titles") or []))) if n}
    if not q_names:
        return None
    item_year = _year_value(item.get("year"))
    item_type = coarse_type(item)
    for key, entry in merged.items():
        entry_type = coarse_type(entry)
        if item_type != "other" and entry_type != "other" and item_type != entry_type \
                and not ({item_type, entry_type} <= {'anime', 'cartoon'}):
            continue
        if item.get("source") == "anilibria" and entry_type not in ("anime", "other"):
            continue
        if entry.get("_has_anilibria") and item_type not in ("anime", "other"):
            continue
        entry_year = _year_value(entry.get("year"))
        if item_year is None or entry_year is None or abs(item_year - entry_year) > 1:
            continue
        e_names = {n for n in (
            normalize_title(entry.get("title", "")), normalize_title(entry.get("original_title", "")),
            *(normalize_title(x) for x in (entry.get("alternative_titles") or []))) if n}
        if q_names & e_names:
            return key
        if item.get("source") == "kodik" and _kodik_is_serial(item.get("kodikLink")) \
                and coarse_type(entry.get("type", "")) == "movie":
            continue
        if entry.get("_has_kodik_serial") and coarse_type(item.get("type", "")) == "movie":
            continue
    return None


def _kodik_is_serial(link: str) -> bool:
    l = str(link or '').lower()
    return '/serial/' in l or '/season/' in l


async def search_kp_cached(q: str, limit: int = 20) -> list[dict]:
    q = (q or "").strip()
    if not q:
        return []
    qn = normalize_title(q)
    full_key = f"kp_search_full_v2_{qn}"
    empty_key = f"kp_search_empty_v2_{qn}"
    cached = get_cache_kp(full_key, KP_SEARCH_TTL_FULL)
    if cached:
        for x in cached:
            if isinstance(x, dict):
                # старый кэш мог быть записан без метки — метим и его
                x.setdefault("source", "kinopoisk")
        return cached
    try:
        results = await kp_provider.search(q, limit=limit)
    except Exception as exc:
        logger.warning("[kp] search failed for %r: %s", q, exc)
        return []
    if not isinstance(results, list):
        results = []
    for x in results:
        if isinstance(x, dict):
            x.setdefault("source", "kinopoisk")
    if results:
        set_cache_kp(full_key, results)
    else:
        set_cache_kp(empty_key, True)
    return results

async def _timed(tag: str, coro, timings: dict | None):
    """Обёртка для замера длительности источника поиска (для админской
    диагностики /api/admin/search/debug). timings=None — без замера,
    нулевой оверхед."""
    if timings is None:
        return await coro
    t0 = time.perf_counter()
    try:
        return await coro
    finally:
        timings[tag] = round((time.perf_counter() - t0) * 1000, 1)

async def _hydrate_search_catalog(q: str, timings: dict | None = None) -> list[dict]:
    kodik_res, anilibria_res, kp_res = await asyncio.gather(
        _timed('kodik', search_kodik(q), timings),
        _timed('anilibria', search_anilibria(q), timings),
        _timed('kinopoisk', search_kp_cached(q), timings),
        return_exceptions=True,
    )
    source_lists = [("kodik", kodik_res), ("anilibria", anilibria_res),
                    ("kinopoisk", kp_res)]
    all_items = []
    for _name, sublist in source_lists:
        if not isinstance(sublist, list):
            continue
        for rank, item in enumerate(sublist):
            if isinstance(item, dict):
                item = dict(item)
                item["_source_rank"] = rank
                all_items.append(item)

    merged = {}
    for item in all_items:
        title = item.get("title", "")
        title_key = normalize_title(title)
        if not title_key:
            continue
        src = item.get("source", "")
        prio = SOURCE_PRIORITY.get(src, 0)
        key = _find_merge_entry(merged, item)
        if key is None:
            key = f"{title_key}|{item_category(item)}|{coarse_type(item)}|{len(merged)}"
            merged[key] = {"title": title, "original_title": item.get("original_title", ""),
                           "alternative_titles": [], "year": item.get("year") or "",
                           "type": item.get("type", ""), "poster": "", "tmdbPoster": "",
                           "description": "", "genres": [], "sources": {}, "kinopoiskId": "",
                           "_has_kodik_serial": (src == "kodik" and _kodik_is_serial(item.get("kodikLink"))),
                           "imdbId": "", "tmdbId": "", "rating_tmdb": None, "rating_kp": None,
                           "rating_imdb": None, "vote_count_tmdb": 0, "_has_anilibria": src == "anilibria",
                           "_category": item_category(item), "_best_relevance": 0, "_field_prio": {}}
        entry = merged[key]
        if src == "kodik" and _kodik_is_serial(item.get("kodikLink")):
            entry["_has_kodik_serial"] = True
        if src == "anilibria":
            entry["_has_anilibria"] = True
        item_relevance = _title_relevance(q, item)
        entry["_best_relevance"] = max(entry["_best_relevance"], item_relevance)
        if item_relevance > _title_relevance(q, entry) or (not entry["title"] and title):
            entry["title"] = title
        if item.get("original_title") and not entry.get("original_title"):
            entry["original_title"] = item["original_title"]
        for name in [title, item.get("original_title"), *(item.get("alternative_titles") or [])]:
            name = (name or "").strip()
            if name and name not in entry["alternative_titles"]:
                entry["alternative_titles"].append(name)
        item_year = item.get("year") or ""
        if item_year:
            old_year = entry.get("year") or ""
            if not old_year:
                entry["year"] = item_year
            elif prio > entry["_field_prio"].get("year", -1) and _years_compatible(item_year, old_year):
                entry["year"] = item_year
            entry["_field_prio"]["year"] = max(prio, entry["_field_prio"].get("year", -1))
        if item.get("type") and (not entry.get("type") or prio > entry["_field_prio"].get("type", -1)):
            entry["type"] = item["type"]; entry["_field_prio"]["type"] = prio
        item_poster = item.get("poster") or ""
        if item_poster and prio >= entry["_field_prio"].get("poster", -1):
            entry["poster"] = item_poster; entry["_field_prio"]["poster"] = prio
        item_desc = item.get("description") or ""
        if item_desc and prio >= entry["_field_prio"].get("description", -1):
            entry["description"] = item_desc; entry["_field_prio"]["description"] = prio
        if item.get("genres"):
            entry["genres"] = list(dict.fromkeys([*(entry.get("genres") or []), *[g for g in item["genres"] if g]]))[:12]
        for field in ("imdbId", "tmdbId", "kinopoiskId"):
            if item.get(field) and not entry.get(field):
                entry[field] = item[field]
        if item.get("rating_kp") is not None and entry.get("rating_kp") is None:
            entry["rating_kp"] = item["rating_kp"]
        if item.get("rating_tmdb") is not None and entry.get("rating_tmdb") is None:
            entry["rating_tmdb"] = item["rating_tmdb"]; entry["vote_count_tmdb"] = item.get("vote_count_tmdb") or 0
        if item.get("rating") is not None and entry.get("rating_kp") is None:
            entry["rating_kp"] = item["rating"]
        if item.get("rating_imdb") is not None and entry.get("rating_imdb") is None:
            entry["rating_imdb"] = item["rating_imdb"]
        if src == "kodik" and "kodik" not in entry["sources"]:
            entry["sources"]["kodik"] = {"link": item.get("kodikLink", ""), "id": item.get("kodikId", ""),
                                          "idType": item.get("kodikIdType", "")}
        elif src == "anilibria" and "anilibria" not in entry["sources"]:
            entry["sources"]["anilibria"] = {"alias": item.get("anilibriaAlias", ""), "id": item.get("anilibriaId", "")}
        elif src == "kinopoisk" and "kinopoisk" not in entry["sources"]:
            entry["sources"]["kinopoisk"] = {"id": item.get("kinopoiskId")}


    for entry in merged.values():
        entry["sources"]["kinobox"] = True
        entry.pop("_category", None); entry.pop("_field_prio", None)
        entry.pop("_has_kodik_serial", None)
        # Взвешенные источники: Кинопоиск — главный (плееры на его id),
        # Kodik — второй, Anilibria — третий.
        src_weights = {"kinopoisk": 22, "kodik": 18, "anilibria": 8}
        entry["_score"] = entry.pop("_best_relevance", 0) + sum(
            src_weights.get(k, 6) for k in entry["sources"] if k != "kinobox")
    final = sorted(merged.values(), key=lambda x: x.pop("_score", 0), reverse=True)
    if final:
        await catalog_upsert(final)
    return final


async def _refresh_search_catalog(q: str):
    key = normalize_title(q)
    if not key:
        return
    async with SEARCH_REFRESH_LOCK:
        if key in SEARCH_REFRESH_TASKS:
            return
        if time.time() - _LAST_REFRESH.get(key, 0) < SEARCH_REFRESH_COOLDOWN:
            return
        SEARCH_REFRESH_TASKS.add(key)
    try:
        await _hydrate_search_catalog(q)
        # каталог пополнился — перезаписываем кэш выдачи свежими данными,
        # иначе протухший кэш отдавался бы вечно (косяк SWR)
        fresh = await _combined_local_search(q, setting('search_results_limit'))
        if fresh:
            set_cache_kp(f"search_global_v2_{key}", fresh)
    except Exception as exc:
        logger.warning("Background search refresh failed for %r: %s", q, exc)
    finally:
        _LAST_REFRESH[key] = time.time()
        async with SEARCH_REFRESH_LOCK:
            SEARCH_REFRESH_TASKS.discard(key)


async def _fast_local_search(q: str, limit: int) -> list[dict]:
    """Быстрый подстрочный поиск по каталогу — тот же механизм, что в админке
    (миллисекунды на миллионе записей). Только точные совпадения, без
    опечаток; ничего не нашёл — просто пустой список."""
    try:
        data = await asyncio.to_thread(
            catalog_admin_list_sync, q, '', 0, 0, False, 1, limit, 0.0, False, '', 'pop')
        items = data.get('items') if isinstance(data, dict) else None
        if items:
            return items
    except Exception:
        pass
    return []


def _merge_local_results(fast: list, tri: list, limit: int) -> list[dict]:
    """Точные совпадения сверху, найденное по опечаткам — следом, без дублей."""
    seen, out = set(), []
    for it in list(fast) + list(tri):
        if not isinstance(it, dict):
            continue
        k = str(it.get('id') or it.get('kinopoiskId') or '') or normalize_title(it.get('title', ''))
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out[:limit]


async def _combined_local_search(q: str, limit: int) -> list[dict]:
    """Локальный поиск: точный (мгновенный) + триграммный (опечатки).
    Триграммы подключаются, только когда точных совпадений меньше полной
    страницы — иначе они не добавят ничего видимого (выдача обрезается по
    лимиту), а ждать их пришлось бы зря. Оба пути пустые → вызывающий
    идёт в Кинопоиск."""
    fast = await _fast_local_search(q, limit)
    if len(fast) >= limit:
        return fast                       # целый экран точных — мгновенно
    tri = await catalog_search(q, limit)  # опечатки (медленнее)
    if not fast:
        return tri
    return _merge_local_results(fast, tri, limit)

@app.get("/api/search/global")
async def global_search(q: str = Query(...)):
    q = q.strip()
    if not q:
        return []
    search_limit = setting('search_results_limit')

    # --- Кэш: тот же запрос в последние 10 минут? Отдаём мгновенно ---
    cache_key = f"search_global_v2_{normalize_title(q)}"
    cached = get_cache_kp(cache_key, 600)
    if isinstance(cached, list):
        return cached

    # --- Протухший кэш (до 7 дней): отдаём СТАРЫЙ результат сразу, свежий
    # пересобираем в фоне — повторный поиск любого запроса мгновенный ---
    stale = get_cache_kp(cache_key, 7 * 86400)
    if isinstance(stale, list) and stale:
        asyncio.create_task(_refresh_search_catalog(q))
        return stale

    local_results = await _combined_local_search(q, search_limit)
    if local_results:
        set_cache_kp(cache_key, local_results)
        asyncio.create_task(_refresh_search_catalog(q))
        return local_results

    # --- Локально пусто: спрашиваем КП, но НЕ дольше 1.2с ---
    # Классика стримингов: пользователь не должен ждать внешние API.
    # Задачу НЕ отменяем по таймауту — она доищет и допишет каталог/кэш,
    # а фронт повторит запрос через пару секунд и получит результат.
    kp_task = asyncio.create_task(_fast_search_sources(q))
    done, _ = await asyncio.wait({kp_task}, timeout=1.2)
    if kp_task in done:
        fast_items = kp_task.result()
        if fast_items:
            fresh = await catalog_get_by_items(fast_items)
            set_cache_kp(cache_key, fresh or [])
            if fresh:
                asyncio.create_task(_slow_search_background(q))
                return fresh
        # КП ответил пусто — честное «не найдено» (негатив-кэш КП живёт 7 дней)
        set_cache_kp(cache_key, [])
        asyncio.create_task(_slow_search_background(q))
        return []

    # --- КП не успел за 1.2с: мгновенно отвечаем пустым списком,
    # фоновая задача доделает и положит результат в кэш/каталог ---
    async def _finish_external():
        try:
            items = await kp_task
            fresh = await catalog_get_by_items(items) if items else []
            set_cache_kp(cache_key, fresh or [])
            asyncio.create_task(_slow_search_background(q))
        except Exception as exc:
            logger.warning("[search] external finish failed: %s", exc)
    asyncio.create_task(_finish_external())
    return []

async def _fast_search_sources(q: str) -> list[dict]:
    """Быстрый источник — только Кинопоиск (кэш 7 дней), ~0.5–1 сек.
    TMDB из поиска убран: его совпадения неточны, а плееры работают
    по kinopoiskId, который отдаёт КП."""
    items = await search_kp_cached(q, 20)
    if not isinstance(items, list) or not items:
        return []
    try:
        await catalog_upsert(items)
    except Exception:
        pass
    return items


async def _slow_search_background(q: str):
    """Kodik + Anilibria в фоне. Результаты попадут в БД, фронт подхватит
    через /api/search/global/updates (уже работает, поллинг каждые 4с)."""
    try:
        kodik_res, anilibria_res = await asyncio.gather(
            search_kodik(q),
            search_anilibria(q),
            return_exceptions=True,
        )
        items = []
        for res in (kodik_res, anilibria_res):
            if isinstance(res, list):
                items.extend(res)
        if not items:
            return
        # Слияние с существующими записями БД
        for it in items:
            kp = str(it.get('kinopoiskId') or '')
            if kp:
                existing = await asyncio.to_thread(catalog_get_by_kp, kp)
                if existing:
                    continue  # уже есть, не дублируем
            try:
                await catalog_upsert([it])
            except Exception:
                pass
        # Сбрасываем кэш поиска — при следующем запросе увидим новые записи
        cache_key = f"search_global_v2_{normalize_title(q)}"
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.execute("DELETE FROM cache WHERE key=?", (cache_key,))
            conn.commit(); conn.close()
        except Exception:
            pass
    except Exception as exc:
        logger.warning("[search] background slow sources failed: %s", exc)

def _cyr_like_variants(q: str) -> list[str]:
    """Варианты регистра запроса: SQLite LIKE нечувствителен к регистру
    только для латиницы — 'стэн' не матчит 'Стэн'."""
    return list({q, q.lower(), q.upper(), q.title(),
                 ' '.join(w.capitalize() for w in q.split())})

def _local_persons_sync(q: str, limit: int = 6) -> list[dict]:
    """Люди из локальной kp_staff (встречались в составах тайтлов)."""
    if len(q) < 2:
        return []
    variants = _cyr_like_variants(q)
    conds = " OR ".join(["(name_ru LIKE ? OR name_en LIKE ?)"] * len(variants))
    params = []
    for v in variants:
        params += [f"%{v}%", f"%{v}%"]
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute(
            f"SELECT staff_id, name_ru, name_en, poster_url, profession FROM kp_staff "
            f"WHERE {conds} LIMIT ?", (*params, limit)).fetchall()
        conn.close()
    except Exception:
        return []
    return [{"staffId": r[0], "nameRu": r[1] or "", "nameEn": r[2] or "",
             "posterUrl": r[3] or "", "profession": r[4] or ""} for r in rows]


@app.get("/api/search/persons")
async def api_search_persons(q: str = Query(...)):
    """Люди в выпадашке поиска: КП API + локальная БД, без дублей."""
    q = (q or '').strip()
    if len(q) < 2:
        return []

    # --- локальные люди (кириллический LIKE нечувствителен к регистру вручную) ---
    local = []
    if len(q) >= 2:
        variants = list({q, q.lower(), q.upper(), q.title(),
                         ' '.join(w.capitalize() for w in q.split())})
        conds = " OR ".join(["(name_ru LIKE ? OR name_en LIKE ?)"] * len(variants))
        params = []
        for v in variants:
            params += [f"%{v}%", f"%{v}%"]
        try:
            conn = sqlite3.connect(DB_PATH)
            rows = conn.execute(
                f"SELECT staff_id, name_ru, name_en, poster_url, profession FROM kp_staff "
                f"WHERE {conds} LIMIT 6", params).fetchall()
            conn.close()
            local = [{"staffId": r[0], "nameRu": r[1] or "", "nameEn": r[2] or "",
                      "posterUrl": r[3] or "", "profession": r[4] or ""} for r in rows]
        except Exception:
            local = []

    # --- люди из КП ---
    cache_key = "kp_persons_search_" + normalize_title(q)
    cached = get_cache_kp(cache_key, KP_SEARCH_TTL_FULL)
    if isinstance(cached, list):
        kp_persons = cached
    elif isinstance(cached, dict) and cached.get("skip"):
        kp_persons = []
    else:
        try:
            fresh = await kp_provider.search_persons(q)
        except Exception as exc:
            logger.warning("[kp] persons search failed for %r: %s", q, exc)
            fresh = None
        if isinstance(fresh, list):
            kp_persons = fresh[:6]
            set_cache_kp(cache_key, kp_persons)
        else:
            kp_persons = []
            set_cache_kp(cache_key, {"skip": True}, 1800)

    # --- склейка без дублей; КП-люди получают staffId из kinopoiskId ---
    seen, merged = set(), []
    for p in (kp_persons or []) + local:
        sid = str(p.get("staffId") or p.get("kinopoiskId") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        merged.append({
            "staffId": sid,
            "nameRu": p.get("nameRu") or "",
            "nameEn": p.get("nameEn") or "",
            "posterUrl": p.get("posterUrl") or "",
            "profession": p.get("profession") or "",
        })
    return merged[:6]

@app.get("/api/search/global/updates")
async def global_search_updates(q: str = Query(...), known: str = Query("")):
    q = q.strip()
    if not q:
        return []
    known_ids = {x.strip() for x in known.split(",") if x.strip()}
    results = await catalog_search(q, setting('search_results_limit'))
    return [item for item in results if str(item.get("id") or "") not in known_ids]


@app.get("/api/catalog/stats")
async def catalog_stats():
    return {"titles": catalog_count(), "catalog_db": CATALOG_DB_PATH, "api": usage_status()}

def _poster_host_ok(url: str) -> bool:
    """Постер реально загрузится через /api/img? SQL-фильтр poster != ''
    пропускает записи, у которых постер — непустая строка с хостом ВНЕ
    белого списка прокси: /api/img ответит 400, фронт нарисует заглушку.
    Такие записи отсеиваются здесь, на странице выдачи."""
    if not url:
        return False
    try:
        return (httpx.URL(url).host or '') in ALLOWED_IMAGE_HOSTS
    except Exception:
        return False


@app.get("/api/catalog/browse")
async def catalog_browse(q: str = Query(''), type: str = Query(''),
                         year_from: int = Query(0), year_to: int = Query(0),
                         rating: float = Query(0), rich: bool = Query(False),
                         genre: str = Query(''), sort: str = Query('pop'),
                         page: int = Query(1), page_size: int = Query(60)):
    """Публичная страница «Каталог»: фильтры + жанр + сортировка.
    sort: pop (популярные, дефолт) | rating | fresh."""
    page_size = max(1, min(page_size, 100))
    sort = sort if sort in ('pop', 'rating', 'fresh', 'year') else 'pop'
    data = await asyncio.to_thread(catalog_admin_list_sync, q, type, year_from, year_to,
                                   False, page, page_size, float(rating), bool(rich),
                                   genre, sort)
    slim = []
    for it in data.pop('items'):
        if rich and not _poster_host_ok(it.get('poster') or ''):
            continue   # постер с чужого хоста всё равно превратится в заглушку
        slim.append({
            'id': it['id'], 'title': it['title'],
            'original_title': it.get('original_title') or '',
            'year': it.get('year') or '', 'type': it.get('type') or '',
            'poster': it.get('poster') or '',
            'rating_kp': it.get('rating_kp'), 'rating_imdb': it.get('rating_imdb'),
            'rating_tmdb': it.get('rating_tmdb'),
            'kinopoiskId': it.get('kinopoiskId') or '',
        })
    data['items'] = slim
    return data

# ==================== РЕЗОЛВ ПЛЕЕРОВ / ТИТЛ ПО ССЫЛКЕ ====================
async def _search_kodik_for_names(names: list[str], limit_per_query: int = 5) -> list[dict]:
    unique_names, seen = [], set()
    for name in names:
        name = (name or "").strip()
        key = normalize_title(name)
        if key and key not in seen:
            seen.add(key)
            unique_names.append(name)
    if not unique_names:
        return []
    batches = await asyncio.gather(*(search_kodik(name) for name in unique_names), return_exceptions=True)
    result, seen_ids = [], set()
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for item in batch[:limit_per_query]:
            identity = item.get("kodikLink") or item.get("kodikId") or (
                normalize_title(item.get("title", "")), item.get("year", ""))
            if identity in seen_ids:
                continue
            seen_ids.add(identity)
            result.append(item)
    return result


def _resolve_canonical_year(value):
    try:
        return int(str(value)[:4]) if value else None
    except (TypeError, ValueError):
        return None


def _strict_names(*sources) -> set[str]:
    """Нормализованные названия для СТРОГОЙ сверки тайтлов:
    'Наруто' == 'наруто', но 'Наруто' != 'Наруто: Ураганные хроники'."""
    names: set[str] = set()
    for s in sources:
        if isinstance(s, dict):
            vals = [s.get("title"), s.get("original_title"),
                    *(s.get("alternativeTitles") or s.get("alternative_titles") or [])]
        else:
            vals = [s]
        for v in vals:
            n = normalize_title(str(v or ""))
            if n:
                names.add(n)
    return names


async def _resolve_playable_sources(title: str, year: str = "", media_type: str = "", original_title: str = "") -> dict:
    """Резолв плееров. Все матчи СТРОГИЕ: нормализованное название кандидата
    должно совпасть с названием тайтла (или алиасами его КП-записи из каталога)
    плюс год ±1 и совместимый тип. Нестрогое совпадение = источник НЕ
    прикрепляется — лечит «открыл тайтл, а в плеере другой»."""
    title = (title or "").strip()
    if not title:
        return {}
    cache_key = "playable_sources_v6_" + "|".join([
        normalize_title(title), str(year or ""), str(media_type or ""), normalize_title(original_title)])
    cached = get_cache_kp(cache_key, 60 * 60 * 12)
    if cached is not None:
        return cached

    query_names = _strict_names(title, original_title)
    local = await catalog_search(title, 10)
    kp_match = None
    for row in local:
        if not row.get("kinopoiskId"):
            continue
        if year and str(row.get("year"))[:4] != str(year)[:4]:
            continue
        if _strict_names(row) & query_names:
            kp_match = row
            break
    if kp_match is None:
        cand = await kp_provider.resolve_by_title(title, year, media_type)
        if isinstance(cand, dict) and (_strict_names(cand) & query_names):
            kp_match = cand
    kp_id = (kp_match or {}).get("kinopoiskId", "")

    # пул имён для сверки кандидатов: запрос + алиасы найденной КП-записи
    pool = set(query_names)
    if kp_match:
        pool |= _strict_names(kp_match)

    names = [title, original_title]
    if kp_match:
        names += [kp_match.get("title") or "", kp_match.get("original_title") or "",
                  *(kp_match.get("alternativeTitles") or kp_match.get("alternative_titles") or [])]
    names = [n for n in dict.fromkeys([x.strip() for x in names if x and x.strip()])]

    kodik_res, anilibria_res = await asyncio.gather(
        _search_kodik_for_names(names),
        asyncio.gather(*(search_anilibria(n) for n in names), return_exceptions=True),
        return_exceptions=True,
    )

    ani_items = []
    if isinstance(anilibria_res, list):
        seen_ani = set()
        for batch in anilibria_res:
            if not isinstance(batch, list):
                continue
            for item in batch[:5]:
                key = item.get("anilibriaId") or item.get("anilibriaAlias") or normalize_title(item.get("title", ""))
                if key in seen_ani:
                    continue
                seen_ani.add(key)
                ani_items.append(item)

    sources = {}
    canonical_year = _resolve_canonical_year(year or (kp_match or {}).get("year"))
    canonical_type = coarse_type(kp_match or {"type": media_type})

    def compatible(item):
        item_year = _resolve_canonical_year(item.get("year"))
        if canonical_year and item_year and abs(canonical_year - item_year) > 1:
            return False
        item_type = coarse_type(item)
        if canonical_type != "other" and item_type != "other" and canonical_type != item_type \
                and not ({canonical_type, item_type} <= {'anime', 'cartoon'}):
            return False
        return True

    def strict(item):
        return bool(_strict_names(item) & pool) and compatible(item)

    # kodik может отдавать значением kinopoisk_id прямо совпадающим с КП тайтла —
    # это точное совпадение (один тайтл, другой сезон с другим годом в их базе),
    # год/название здесь уже не проверяем
    for item in kodik_res if isinstance(kodik_res, list) else []:
        item_kp = str(item.get("kinopoiskId") or "")
        if (kp_id and item_kp == str(kp_id)) or strict(item):
            sources["kodik"] = {"link": item.get("kodikLink", ""), "id": item.get("kodikId", ""),
                                "idType": item.get("kodikIdType", ""), "title": item.get("title", "")}
            break
    for item in ani_items:
        if strict(item):
            sources["anilibria"] = {"alias": item.get("anilibriaAlias", ""),
                                    "id": item.get("anilibriaId", ""), "title": item.get("title", "")}
            break
    if kp_id:
        sources["kinobox"] = {"kinopoiskId": str(kp_id)}

    result = {"sources": sources, "kinopoiskId": str(kp_id) if kp_id else "", "kinopoiskIdTrusted": bool(kp_id)}
    if kp_match:
        enriched = dict(kp_match)
        enriched.update({"sources": sources, "kinopoiskId": str(kp_id) if kp_id else ""})
        await catalog_upsert([enriched])
    set_cache_kp(cache_key, result)
    return result


@app.get("/api/title/resolve-sources")
async def resolve_title_sources(title: str = Query(...), year: str = Query(""),
                                type: str = Query(""), original_title: str = Query("")):
    return await _resolve_playable_sources(title, year, type, original_title)


PLAYINFO_HTTP_CLIENT: httpx.AsyncClient | None = None
_PLAYER_INFO_CACHE: dict[str, tuple[float, dict]] = {}


async def _get_playinfo_client():
    global PLAYINFO_HTTP_CLIENT
    if PLAYINFO_HTTP_CLIENT is None:
        PLAYINFO_HTTP_CLIENT = httpx.AsyncClient(
            timeout=12.0, follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
                "Referer": "https://cha3er.github.io/",
                "Accept": "text/html,*/*",
            },
        )
    return PLAYINFO_HTTP_CLIENT


def _uniq_json_seq(seq):
    """Убирает дубли, сохраняя порядок (элементы могут быть dict)."""
    seen, out = set(), []
    for x in seq:
        try:
            key = json.dumps(x, sort_keys=True, ensure_ascii=False) if isinstance(x, dict) else x
        except (TypeError, ValueError):
            key = None
        if key is not None and key in seen:
            continue
        seen.add(key)
        out.append(x)
    return out


@app.get("/api/source/player-info")
async def source_player_info(url: str = Query(...)):
    """Внутренние данные плеера (сезоны/серии/озвучки) alloha/kodik для
    внешнего управления. Кеш 3ч в памяти."""
    u = (url or '').strip()
    if not u.startswith('http'):
        return {}
    try:
        p = urlparse(u)
        host = (p.netloc or '').lower()
    except ValueError:
        return {}
    if 'stravers' in host or 'alloha' in host:
        pass  # alloha ниже
    elif 'kodik' in host or 'kodik' in u:
        pass  # kodik ниже
    else:
        return {}
    now = time.time()
    cached = _PLAYER_INFO_CACHE.get(u)
    if cached and now - cached[0] < 3 * 3600:
        return cached[1]
    try:
        client = await _get_playinfo_client()
        r = await client.get(u, headers={"Referer": "https://cha3er.github.io/"})
        if r.status_code != 200:
            return {}
        html = r.text
        if 'stravers' in host or 'alloha' in host:
            m = re.search(r"const fileList = JSON\.parse\('(.*?)'\);", html, re.S)
            if not m:
                return {}
            raw = m.group(1).replace("\\'", "'")
            try:
                data = json.loads(raw)
            except Exception:
                return {}
            if not isinstance(data, dict):
                return {}
            all_s = data.get('all') or {}
            seasons = []
            tr_union = {}
            st_map = {}
            ep_keys_map = {}
            ep_ids_map = {}
            is_movie = str(data.get('type') or '').lower() == 'movie'
            if is_movie:
                # фильм: all = {theatrical: {t<id>: {<качество>: {...}}}, ...} —
                # версии + озвучки (вложенность уровней), без сезонов/серий
                def _movie_entries(x):
                    out = []
                    if isinstance(x, dict):
                        if 'id_translation' in x:
                            out.append(x)
                        else:
                            for v in x.values():
                                out.extend(_movie_entries(v))
                    elif isinstance(x, list):
                        for v in x:
                            out.extend(_movie_entries(v))
                    return out
                mids = set()
                for _, tblock in all_s.items():
                    for tv in _movie_entries(tblock):
                        tid = str(tv.get('id_translation') or '').strip()
                        if not tid.isdigit():
                            continue
                        mids.add(int(tid))
                        name = str(tv.get('translation') or '')
                        qual = str(tv.get('quality') or '')
                        key = int(tid)
                        if key not in tr_union or (qual and not tr_union[key].get('quality')):
                            tr_union[key] = {"id": key, "name": name, "quality": qual}
                if mids:
                    st_map[1] = sorted(mids)
                    ep_keys_map[1] = [1]
                    ep_ids_map[1] = {1: sorted(mids)}
                    seasons = [{"n": 1, "count": 1}]
            s_keys = []
            if not seasons:
                try:
                    s_keys = sorted(all_s.keys(), key=lambda x: int(x))
                except Exception:
                    s_keys = list(all_s.keys())
            for sk in ([] if is_movie else s_keys):
                ep_block = all_s.get(sk) or {}
                if not isinstance(ep_block, dict) or not ep_block:
                    continue
                # качество ключей серий может быть числовым
                ep_keys = [k for k in ep_block.keys()]
                n = None
                try:
                    n = int(sk)
                except (TypeError, ValueError):
                    pass
                if n is None:
                    continue
                count = len(ep_keys)
                ids = set()
                ep_map = {}          # номер серии -> [id_translation,...]
                for ek in ep_keys:
                    try:
                        epn = int(float(ek))
                    except (TypeError, ValueError):
                        continue
                    block = ep_block.get(ek) or {}
                    if not isinstance(block, dict):
                        continue
                    ep_tids = ep_map.get(epn, [])
                    for tk, tv in block.items():
                        if not isinstance(tv, dict):
                            continue
                        tid = str(tv.get('id_translation') or '').strip()
                        if not tid.isdigit():
                            continue
                        ids.add(int(tid))
                        if int(tid) not in ep_tids:
                            ep_tids.append(int(tid))
                        name = str(tv.get('translation') or '')
                        qual = str(tv.get('quality') or '')
                        key = int(tid)
                        if key not in tr_union or (qual and not tr_union[key].get('quality')):
                            tr_union[key] = {"id": key, "name": name, "quality": qual}
                    ep_map[epn] = sorted(ep_tids)
                st_map[n] = sorted(ids)
                seasons.append({"n": n, "count": count})
                ep_keys_map[n] = sorted(ep_map.keys())
                ep_ids_map[n] = ep_map
            active = data.get('active') or {}
            result = {
                "type": "alloha",
                "kind": "movie" if is_movie else "serial",
                "seasons": seasons,
                "translations": [tr_union[k] for k in sorted(tr_union.keys())],
                "seasonTranslations": {str(k): v for k, v in st_map.items()},
                "epKeys": {str(k): v for k, v in ep_keys_map.items()},
                "epTranslations": {str(k): {str(e): v for e, v in m.items()} for k, m in ep_ids_map.items()},
                "active": {
                    "season": active.get('seasons') if isinstance(active.get('seasons'), int) else None,
                    "episode": active.get('episode') if isinstance(active.get('episode'), int) else None,
                    "translation": active.get('id_translation') if isinstance(active.get('id_translation'), int) else None,
                },
            }
            _PLAYER_INFO_CACHE[u] = (now, result)
            return result
        else:  # kodik
            sels = re.findall(r"<select[^>]*>(.*?)</select>", html, re.S)
            parsed = []
            for s in sels:
                opts = re.findall(r"<option[^>]*value=\"([^\"]*)\"[^>]*>(.*?)</option>", s, re.S)
                parsed.append(opts)
            if len(parsed) < 2:
                return {}
            res = {"type": "kodik", "seasons": [], "episodesCurrent": [], "translations": []}
            # сел 0 — сезоны, сел 1 — серии текущего сезона, сел 2 — озвучки
            for i, opts in enumerate(parsed[:3]):
                for v, label in opts:
                    label = re.sub(r"\s+", " ", label).strip()
                    try:
                        if i == 0:
                            m = re.search(r"(\d+)", label)
                            if m:
                                res["seasons"].append({"n": int(m.group(1)), "label": label})
                        elif i == 1:
                            m = re.search(r"(\d+)", label)
                            if m:
                                res["episodesCurrent"].append(int(m.group(1)))
                        else:
                            # value = id озвучки, в лейбле обычно «Название (N эп.)»
                            cnt = None
                            mm = re.search(r"\((\d+)\s*эп", label)
                            if mm:
                                cnt = int(mm.group(1))
                            name = re.sub(r"\s*\(\d+\s*эп\.?\)", "", label).strip()
                            res["translations"].append({"id": int(v) if str(v).isdigit() else v, "name": name, "count": cnt})
                    except Exception:
                        continue
            res["seasons"] = _uniq_json_seq(res["seasons"])
            res["episodesCurrent"] = _uniq_json_seq(res["episodesCurrent"])
            res["translations"] = _uniq_json_seq(res["translations"])
            m_act = re.search(r"var translationId = (\d+);", html)
            if m_act:
                res["active"] = {"translation": int(m_act.group(1))}
            _PLAYER_INFO_CACHE[u] = (now, res)
            return res
    except Exception:
        import traceback as _tb
        logger.warning("[player-info] failed for %s: %s", u[:80], _tb.format_exc()[-600:])
        return {}


TMDB_SEASONS_CACHE: dict[str, tuple[float, dict]] = {}


@app.get("/api/title/seasons")
async def title_seasons(tmdb: str = Query(...)):
    """Сезоны и серии с TMDB — для внешнего управления сериями (alloha/kodik).
    Ответ: {seasons: [{season: 1, count: 12, episodes: [1..12]}], total: N}."""
    tmdb_id = (tmdb or '').strip()
    if not tmdb_id.isdigit() or not TMDB_API_KEY:
        return {"seasons": [], "total": 0}
    cached = TMDB_SEASONS_CACHE.get(tmdb_id)
    now = asyncio.get_event_loop().time() if hasattr(asyncio, 'get_event_loop') else 0
    if cached and now - cached[0] < 6 * 3600 and isinstance(cached[1], dict):
        return cached[1]
    data = await _tmdb_get(f"/tv/{int(tmdb_id)}")
    seasons = []
    total = 0
    if isinstance(data, dict):
        for s in (data.get('seasons') or []):
            try:
                n = int(s.get('season_number') or 0)
                ec = int(s.get('episode_count') or 0)
            except (TypeError, ValueError):
                continue
            if n < 1 or ec < 1:
                continue  # спецсезон 0 / пустые не нужны
            seasons.append({"season": n, "count": ec, "episodes": list(range(1, ec + 1))})
            total += ec
    result = {"seasons": seasons, "total": total}
    TMDB_SEASONS_CACHE[tmdb_id] = (now, result)
    return result


async def _tmdb_details_item(tmdb_id: int, media_type: str | None = None):
    variants = [media_type] if media_type in ('movie', 'tv') else ['movie', 'tv']
    for t in variants:
        data = await _tmdb_get(f"/{t}/{tmdb_id}")
        if isinstance(data, dict) and (data.get('title') or data.get('name')):
            item = _tmdb_home_item(data, forced_type=t)
            # IMDb-мост: external_ids бесплатны. Проставленный imdbId позволяет
            # catalog_upsert склеить TMDB-карточку с записью Кинопоиска по
            # общему imdb_id (шаг 1 в _find_existing); kinopoisk_id, если TMDB
            # его отдаёт, — сразу даёт рабочий /film/<id>/.
            ext = await _tmdb_get(f"/{t}/{tmdb_id}/external_ids")
            if isinstance(ext, dict):
                imdb = str(ext.get('imdb_id') or '')
                kp = str(ext.get('kinopoisk_id') or '')
                if imdb:
                    item['imdbId'] = imdb
                if kp.isdigit():
                    item['kinopoiskId'] = kp
            return item
    return None


@app.get("/api/title/by-key")
async def title_by_key(key: str = Query(...)):
    """Карточка тайтла по ключу: kp:123 | tmdb:456[:Фильм|:Сериал] | imdb:tt.. |
    kodik:.. | anilibria:.. | title:<нормализованное название>:<год>:<тип>"""
    key = (key or '').strip()
    if not key or ':' not in key:
        raise HTTPException(400, "Некорректный ключ тайтла")
    scheme, _, tail = key.partition(':')
    tail = tail.strip()

    def _split_type(value: str):
        parts = value.split(':', 1)
        ident = parts[0].strip()
        mt = None
        if len(parts) > 1:
            low = parts[1].strip().lower()
            if low.startswith('сериал'):
                mt = 'tv'
            elif low.startswith('фильм'):
                mt = 'movie'
        return ident, mt

    rec = None
    if scheme == 'kp':
        ident, _ = _split_type(tail)
        if ident.isdigit():
            rec = await asyncio.to_thread(catalog_get_by_kp, ident)
            if not rec:
                det = await kp_provider.details(ident)
                if det:
                    await catalog_upsert([det])
                    rec = await asyncio.to_thread(catalog_get_by_kp, ident)
    elif scheme == 'tmdb':
        ident, mt = _split_type(tail)
        rec = await asyncio.to_thread(catalog_get_by_field, 'tmdb_id', ident)
        if not rec and TMDB_API_KEY and ident.isdigit():
            rec = await _tmdb_details_item(int(ident), mt)
            if rec:
                await catalog_upsert([rec])
                # upsert мог склеить карточку с КП-записью по общему imdb —
                # перечитываем из БД, чтобы отдать каноничную запись
                # (с kinopoiskId — фронт сразу подменит адрес на /film/)
                rec = (await asyncio.to_thread(catalog_get_by_field, 'tmdb_id', ident)) or rec
    elif scheme == 'imdb':
        ident, _ = _split_type(tail)
        rec = await asyncio.to_thread(catalog_get_by_field, 'imdb_id', ident)
    elif scheme == 'kodik':
        ident, _ = _split_type(tail)
        rec = await asyncio.to_thread(catalog_get_by_field, 'kodik_id', ident)
    elif scheme == 'anilibria':
        ident, _ = _split_type(tail)
        rec = await asyncio.to_thread(catalog_get_by_field, 'anilibria_id', ident)
    elif scheme == 'title':
        norm = normalize_title(tail.split(':', 1)[0])
        rec = await asyncio.to_thread(catalog_get_by_title_norm, norm)
    if not rec:
        raise HTTPException(404, "Тайтл не найден в каталоге")
    return rec


async def find_kp_id_cached(title: str, year: str = "", media_type: str = ""):
    """kinopoiskId по названию — ТОЛЬКО строгое совпадение имён.
    Фuzzy-матч убран: из-за него kinobox подхватывал похожие тайтлы."""
    cache_key = f"kp_match_v7_{normalize_title(title)}_{year}_{media_type}"
    cached = get_cache_kp(cache_key)
    if cached is not None:
        return cached
    query_names = _strict_names(title)
    local = await catalog_search(title, 10)
    match = None
    for row in local:
        if not row.get("kinopoiskId"):
            continue
        if year and str(row.get("year"))[:4] != str(year)[:4]:
            continue
        if _strict_names(row) & query_names:
            match = row
            break
    if match is None:
        cand = await kp_provider.resolve_by_title(title, year, media_type)
        if isinstance(cand, dict) and (_strict_names(cand) & query_names):
            match = cand
    result = match or {}
    if result:
        await catalog_upsert([result])
    set_cache_kp(cache_key, result)
    return result


@app.get("/api/kinopoisk/resolve")
async def resolve_kinopoisk_id(title: str = Query(...), year: str = Query(""), type: str = Query("")):
    result = await find_kp_id_cached(title, year, type)
    return {"kinopoiskId": result.get("kinopoiskId", "") if result else ""}


@app.get("/api/kinopoisk/usage")
def kinopoisk_usage():
    return usage_status()


@app.get("/api/anilibria/release/{id_or_alias}")
async def anilibria_release(id_or_alias: str):
    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            resp = await client.get(
                f"{ANILIBERTY_BASE}/anime/releases/{id_or_alias}",
                params={"include": "episodes,genres,type,poster,name,description"})
            resp.raise_for_status()
            data = resp.json()
            if data.get("poster"):
                for key in ("preview", "thumbnail"):
                    val = data["poster"].get(key)
                    if val and not val.startswith("http"):
                        data["poster"][key] = "https://aniliberty.top" + val
            if data.get("episodes"):
                for ep in data["episodes"]:
                    for q in ("hls_480", "hls_720", "hls_1080"):
                        val = ep.get(q)
                        if val and not val.startswith("http"):
                            ep[q] = "https://aniliberty.top" + val
            return data
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/kodik/embed")
def kodik_embed(id: str = Query(...), id_type: str = Query(...)):
    try:
        parser = get_kodik_parser()
        if parser is None:
            raise RuntimeError("Kodik temporarily unavailable")
        return {"link": parser.get_embed_link(id=id, id_type=id_type, https=True)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ==================== ДЕТАЛИ КП: ФОРМАТИРОВАНИЕ ФАКТОВ ====================
_MPAA_LABELS = {'PG13': 'PG-13', 'NC17': 'NC-17'}
_MONTHS_RU = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля',
              'августа', 'сентября', 'октября', 'ноября', 'декабря')


def _fmt_money(amount, symbol='$') -> str:
    try:
        return f"{symbol}{int(amount):,}".replace(',', ' ')
    except (TypeError, ValueError):
        return ''


def _fmt_date_ru(iso) -> str:
    s = str(iso or '')[:10]
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        return ''
    y, m, d = s.split('-')
    m = int(m)
    return f"{int(d)} {_MONTHS_RU[m - 1]} {y}" if 1 <= m <= 12 else ''


def _fmt_runtime(minutes) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return ''
    if minutes <= 0:
        return ''
    h, m = divmod(minutes, 60)
    return f"{h} ч {m} мин" if (h and m) else (f"{h} ч" if h else f"{m} мин")


def _fmt_mpaa(value) -> str:
    v = str(value or '').upper().replace('-', '')
    return _MPAA_LABELS.get(v, v) if v else ''


def _staff_names(staff: list, key: str, limit: int = 4) -> str:
    """'Крис МакКенна, Эрик Соммерс, Стэн Ли, ...' по professionKey."""
    names, more = [], False
    for p in (staff or []):
        if str(p.get('professionKey') or '').upper() != key:
            continue
        n = str(p.get('nameRu') or p.get('nameEn') or '').strip()
        if not n:
            continue
        if len(names) < limit:
            names.append(n)
        else:
            more = True
    return (', '.join(names) + (', ...' if more else '')) if names else ''

# ==================== ДЕТАЛИ КП: ХРАНЕНИЕ В БД ====================
def _load_kp_title_details(kp_id: str) -> dict | None:
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT facts_json, trailers_json, similars_json, sequels_json, incomplete, retry_at "
                           "FROM kp_title_details WHERE kp_id=?", (str(kp_id),)).fetchone()
        conn.close()
        if not row:
            return None
        return {
            "facts": json.loads(row[0] or '{}'),
            "trailers": json.loads(row[1] or '[]'),
            "similars": json.loads(row[2] or '[]'),
            "sequels": json.loads(row[3] or '[]'),
            "incomplete": bool(row[4]),
            "retry_at": float(row[5] or 0),
        }
    except Exception:
        return None


def _save_kp_title_details(kp_id: str, facts: dict, trailers: list,
                           similars: list, sequels: list) -> None:
    """Сохраняет детали + метку полноты. Если тайтл ещё не вышел и данные
    пустые — помечаем как incomplete с retry через 24ч, чтобы при следующем
    открытии перезапросить КП (когда данные появятся)."""
    # Полнота: есть факты И (трейлеры ИЛИ состав) = тайтл вышел, данные полные
    incomplete = not (facts and (trailers or similars))
    retry_at = time.time() + 86400 if incomplete else 0  # 24 часа
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("INSERT OR REPLACE INTO kp_title_details "
                     "(kp_id, facts_json, trailers_json, similars_json, sequels_json, updated_at, incomplete, retry_at) "
                     "VALUES(?,?,?,?,?,?,?,?)",
                     (str(kp_id), json.dumps(facts, ensure_ascii=False),
                      json.dumps(trailers, ensure_ascii=False),
                      json.dumps(similars, ensure_ascii=False),
                      json.dumps(sequels, ensure_ascii=False), time.time(),
                      1 if incomplete else 0, retry_at))
        conn.commit(); conn.close()
    except Exception:
        pass


def _load_kp_staff_for_title(kp_id: str) -> list[dict]:
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("""SELECT ts.staff_id, ts.profession_key,
                                      s.name_ru, s.name_en, s.poster_url, s.profession
                               FROM kp_title_staff ts
                               LEFT JOIN kp_staff s ON s.staff_id = ts.staff_id
                               WHERE ts.kp_id=?
                               ORDER BY ts.rowid""", (str(kp_id),)).fetchall()
        conn.close()
        out = []
        for r in rows:
            out.append({
                "staffId": str(r[0] or ""),
                "professionKey": r[1] or "",
                "nameRu": r[2] or "",
                "nameEn": r[3] or "",
                "posterUrl": r[4] or "",
                "professionText": r[5] or "",
            })
        return out
    except Exception:
        return []

def _save_kp_staff_for_title(kp_id: str, staff: list, title_info: dict) -> None:
    try:
        conn = sqlite3.connect(DB_PATH)
        for p in staff:
            sid = str(p.get("staffId") or "")
            if not sid:
                continue
            conn.execute("INSERT OR REPLACE INTO kp_staff "
                         "(staff_id, name_ru, name_en, poster_url, profession, updated_at) "
                         "VALUES(?,?,?,?,?,?)",
                         (sid, p.get("nameRu") or "", p.get("nameEn") or "",
                          p.get("posterUrl") or "", p.get("professionText") or "", time.time()))
            conn.execute("INSERT OR REPLACE INTO kp_title_staff "
                         "(kp_id, staff_id, profession_key, title, poster, year, type, rating_kp) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (str(kp_id), sid, p.get("professionKey") or "",
                          title_info.get("title") or "", title_info.get("poster") or "",
                          str(title_info.get("year") or ""), title_info.get("type") or "",
                          title_info.get("rating_kp")))
        conn.commit(); conn.close()
    except Exception:
        pass


def _staff_list(staff: list, key: str) -> list[dict]:
    """[{'name': 'Крис МакКенна', 'staff_id': 123}, ...] по professionKey."""
    out = []
    for p in (staff or []):
        if str(p.get('professionKey') or '').upper() == key:
            sid = str(p.get('staffId') or '')
            name = str(p.get('nameRu') or p.get('nameEn') or '').strip()
            if name or sid:
                out.append({"name": name, "staff_id": sid})
    return out

@app.get("/api/kinopoisk/details/{kp_id}")
async def api_kp_details(kp_id: str):
    """Полная карточка. Данные сохраняются в БД НАВСЕГДА, обновление —
    только принудительно (POST /api/admin/title-details/clear)."""
    # ---------- 1. Базовая карточка ----------
    local = await asyncio.to_thread(catalog_get_by_kp, str(kp_id))
    title_data = None
    rating_kp = rating_imdb = None
    if local and (local.get("rating_kp") is not None or local.get("rating_imdb") is not None
                  or (local.get("description") or "").strip()):
        title_data = {"kinopoiskId": str(kp_id), "title": local.get("title", ""),
                      "poster": local.get("poster", ""), "cover": local.get("cover", ""),
                      "description": local.get("description", ""), "year": local.get("year", ""),
                      "type": local.get("type") or "",
                      "genres": local.get("genres", []) or [],
                      "countries": local.get("countries", []) or []}
        rating_kp = local.get("rating_kp")
        rating_imdb = local.get("rating_imdb")

    fresh = None
    raw = {}
    if title_data is None:
        fresh = await kp_provider.details(str(kp_id))
        if fresh:
            fresh = dict(fresh)
            fresh["kinopoiskId"] = str(kp_id)
            try:
                await catalog_upsert([fresh])
            except Exception:
                pass
            raw = fresh.get("raw") if isinstance(fresh.get("raw"), dict) else {}
            title_data = {"kinopoiskId": str(kp_id), "title": fresh.get("title", ""),
                          "poster": fresh.get("poster", ""),
                          "cover": raw.get("backdropUrl") or raw.get("coverUrl") or "",
                          "description": fresh.get("description", ""), "year": fresh.get("year", ""),
                          "type": catalog_display_type(fresh) or "",
                          "genres": fresh.get("genres", []) or [],
                          "countries": fresh.get("countries", []) or []}
            rating_kp = fresh.get("rating_kp")
            rating_imdb = fresh.get("rating_imdb")
    else:
        fresh = await kp_provider.details(str(kp_id))
        if fresh:
            fresh = dict(fresh)
            raw = fresh.get("raw") if isinstance(fresh.get("raw"), dict) else {}
            for f in ("poster", "description", "year"):
                if not title_data.get(f):
                    title_data[f] = fresh.get(f) or ""
            if not title_data.get("cover"):
                title_data["cover"] = raw.get("backdropUrl") or raw.get("coverUrl") or ""
            if not title_data.get("genres"):
                title_data["genres"] = fresh.get("genres", []) or []
            if not title_data.get("countries"):
                title_data["countries"] = fresh.get("countries", []) or []
            if rating_kp is None:
                rating_kp = fresh.get("rating_kp")
            if rating_imdb is None:
                rating_imdb = fresh.get("rating_imdb")
            try:
                await catalog_upsert([fresh])
            except Exception:
                pass

    if title_data is None:
        title_data = {}

    # ---------- 2. Сохранённые детали ----------
    saved = await asyncio.to_thread(_load_kp_title_details, str(kp_id))
    facts = saved.get("facts", {}) if saved else {}
    trailers = saved.get("trailers", []) if saved else []
    similars = saved.get("similars", []) if saved else []
    sequels = saved.get("sequels", []) if saved else []
    staff = await asyncio.to_thread(_load_kp_staff_for_title, str(kp_id))

    # Миграция v2 могла очистить состав, когда факты/трейлеры уже сохранены.
    # Дозапрашиваем ТОЛЬКО людей (1 запрос КП) — без пересборки фактов и трейлеров.
    if saved is not None and not staff:
        staff_list = await kp_provider.staff(kp_id)
        if isinstance(staff_list, list) and staff_list:
            title_info = {"title": title_data.get("title") or "",
                          "poster": title_data.get("poster") or "",
                          "year": title_data.get("year") or "",
                          "type": title_data.get("type") or "",
                          "rating_kp": rating_kp}
            await asyncio.to_thread(_save_kp_staff_for_title, str(kp_id), staff_list, title_info)
            staff = await asyncio.to_thread(_load_kp_staff_for_title, str(kp_id))

    # ---------- 3. Первый раз — собрать и сохранить ----------
    # Раздел 3 запускается если: (а) нет сохранённых данных, (б) нет состава,
    # (в) запись помечена как incomplete И прошло 24ч с момента сохранения
    needs_refill = (saved is None or not staff or
                    (saved.get("incomplete") and time.time() >= saved.get("retry_at", 0)))
    if needs_refill:
        if not hasattr(kp_provider, 'sequels'):
            logger.error("[kp-details] НЕТ метода provider.sequels()! Сиквелы не загрузятся. "
                         "Добавь его в kinopoisk_provider.py.")
        tasks = [kp_provider.staff(kp_id), kp_provider.box_office(kp_id),
                 kp_provider.videos(kp_id), kp_provider.similars(kp_id),
                 kp_provider.distributions(kp_id)]
        if hasattr(kp_provider, 'sequels'):
            tasks.append(kp_provider.sequels(kp_id))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        def pick(x, default):
            return x if isinstance(x, type(default)) else default

        staff_list = pick(results[0], [])
        box = pick(results[1], {})
        vids = pick(results[2], [])
        sims = pick(results[3], [])
        dist = pick(results[4], [])
        seqs = pick(results[5], []) if len(results) > 5 else []
        vids_failed = not isinstance(results[2], list)
        seqs_failed = len(results) > 5 and not isinstance(results[5], list)

        if staff_list and not staff:
            title_info = {"title": title_data.get("title") or "",
                          "poster": title_data.get("poster") or "",
                          "year": title_data.get("year") or "",
                          "type": title_data.get("type") or "",
                          "rating_kp": rating_kp}
            await asyncio.to_thread(_save_kp_staff_for_title, str(kp_id), staff_list, title_info)
            staff = await asyncio.to_thread(_load_kp_staff_for_title, str(kp_id))

        if not facts:
            def money(t):
                v = box.get(t)
                return _fmt_money(v[0], v[1]) if isinstance(v, tuple) else ''

            world, usa = box.get('WORLD'), box.get('USA')
            if isinstance(world, tuple) and isinstance(usa, tuple) and world[0] > usa[0] > 0:
                gross_world = f"+ {_fmt_money(world[0] - usa[0], world[1])} = {_fmt_money(world[0], world[1])}"
            else:
                gross_world = money('WORLD')

            premiere_world = premiere_ru = ''
            for d_ in dist:
                if not isinstance(d_, dict):
                    continue
                dt = _fmt_date_ru(d_.get('date'))
                if not dt:
                    continue
                t = str(d_.get('type') or '')
                if t.startswith('WORLD') and not premiere_world:
                    premiere_world = dt
                elif ('RUSSIA' in t or t == 'RUS' or 'PREMIERE_RU' in t) and not premiere_ru:
                    premiere_ru = dt

            # жанры без дублей (каталог мог склеить TMDB+КП)
            _seen_g, genres_list = set(), []
            for _g in (title_data.get("genres") or
                       [g.get('genre') for g in (raw.get('genres') or []) if isinstance(g, dict)]):
                _gn = str(_g or '').strip()
                if _gn and _gn.lower() not in _seen_g:
                    _seen_g.add(_gn.lower())
                    genres_list.append(_gn)

            age = str(raw.get("ratingAgeLimits") or "").replace("age", "").replace("AGE", "")
            age = age + "+" if age else ""

            facts = {
                "year": str(raw.get("year") or title_data.get("year") or ""),
                "countries": ", ".join(str(x) for x in (title_data.get("countries") or []) if x),
                "genres": ", ".join(genres_list),
                "slogan": str(raw.get("slogan") or ""),
                "directors": _staff_list(staff_list, 'DIRECTOR'),
                "writers": _staff_list(staff_list, 'WRITER'),
                "producers": _staff_list(staff_list, 'PRODUCER'),
                "operators": _staff_list(staff_list, 'OPERATOR'),
                "composers": _staff_list(staff_list, 'COMPOSER'),
                "designers": _staff_list(staff_list, 'PAINTER'),
                "editors": _staff_list(staff_list, 'EDITOR'),
                "budget": money('BUDGET'),
                "gross_usa": money('USA'),
                "gross_world": gross_world,
                "premiere_world": premiere_world,
                "premiere_russia": premiere_ru,
                "mpaa": _fmt_mpaa(raw.get("ratingMpaa")),
                "age": age,
                "runtime": _fmt_runtime(raw.get("filmLength")),
            }
            facts = {k: v for k, v in facts.items() if v}

        if not trailers:
            trailers = [v for v in vids if isinstance(v, dict) and v.get("url")][:8]
            if not trailers and raw.get("videoURL"):
                trailers = [{"url": raw["videoURL"]}]

        if not similars:
            rich = []
            for s in sims[:20]:
                if not isinstance(s, dict) or not s.get('filmId'):
                    continue
                try:
                    rec = await asyncio.to_thread(catalog_get_by_kp, str(s['filmId']))
                except Exception:
                    rec = None
                rich.append({"filmId": str(s['filmId']),
                             "nameRu": s.get('nameRu') or s.get('nameEn') or '',
                             "poster": (rec or {}).get('poster') or ""})
            similars = rich

        if not sequels:
            rich = []
            for s in (seqs[:20] if isinstance(seqs, list) else []):
                if not isinstance(s, dict) or not s.get('filmId'):
                    continue
                try:
                    rec = await asyncio.to_thread(catalog_get_by_kp, str(s['filmId']))
                except Exception:
                    rec = None
                rich.append({
                    "filmId": str(s['filmId']),
                    "nameRu": s.get('nameRu') or s.get('nameEn') or '',
                    "nameEn": s.get('nameEn') or '',
                    "poster": (rec or {}).get('poster') or s.get('poster') or "",
                    "year": (rec or {}).get('year') or "",
                    "relation": str(s.get('relation') or '').upper(),
                })
            sequels = rich

        # Сохраняем ВСЕГДА (даже пустые) — метка incomplete проставится в _save,
        # и через 24ч будет повторная попытка если данных всё ещё нет
        await asyncio.to_thread(_save_kp_title_details, str(kp_id), facts, trailers, similars, sequels)

    # ---------- 4. Ответ ----------
    actors = [p for p in staff if p.get("professionKey") == "ACTOR"]
    voice = [p for p in staff if p.get("professionKey") == "VOICE_ACTOR"]
    return {
        "title": title_data,
        "rating_kp": rating_kp,
        "rating_imdb": rating_imdb,
        "trailers": trailers,
        "staff": actors[:100],
        "voice_staff": voice[:16],
        "actors_total": len(actors),
        "voice_total": len(voice),
        "similars": similars[:20],
        "sequels": sequels[:20],
        "facts": facts,
    }

def _person_row_sync(staff_id: str):
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT name_ru, name_en, poster_url, profession, "
                           "birth_date, death_date, facts_json, films_synced "
                           "FROM kp_staff WHERE staff_id=?", (staff_id,)).fetchone()
        conn.close()
    except Exception:
        return None
    if not row:
        return None
    return {
        "staffId": staff_id, "nameRu": row[0] or "", "nameEn": row[1] or "",
        "posterUrl": row[2] or "", "profession": row[3] or "",
        "birthDate": row[4] or "", "deathDate": row[5] or "",
        "facts": json.loads(row[6] or '{}'), "films_synced": int(row[7] or 0),
    }


def _save_person_row(staff_id: str, fresh: dict) -> None:
    try:
        conn = sqlite3.connect(DB_PATH)
        facts_json = json.dumps({
            "growth": fresh.get("growth") or "",
            "birthPlace": fresh.get("birthPlace") or "",
            "biography": fresh.get("facts") or "",
        }, ensure_ascii=False)
        conn.execute("INSERT OR REPLACE INTO kp_staff "
                     "(staff_id, name_ru, name_en, poster_url, profession, "
                     "birth_date, death_date, facts_json, updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (staff_id, fresh.get("nameRu") or "", fresh.get("nameEn") or "",
                      fresh.get("posterUrl") or "", fresh.get("profession") or "",
                      fresh.get("birthDate") or "", fresh.get("deathDate") or "",
                      facts_json, time.time()))
        conn.commit(); conn.close()
    except Exception:
        pass


def _mark_person_films_synced(staff_id: str) -> None:
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE kp_staff SET films_synced=1, updated_at=? WHERE staff_id=?",
                     (time.time(), str(staff_id)))
        conn.commit(); conn.close()
    except Exception:
        pass


def _person_titles_sync(staff_id: str) -> list[dict]:
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("""SELECT kp_id, profession_key, title, poster, year, type, rating_kp, role
                               FROM kp_person_films WHERE staff_id=?
                               ORDER BY year DESC""", (staff_id,)).fetchall()
        conn.close()
        return [{"kinopoiskId": r[0], "profession": r[1], "title": r[2] or "",
                 "poster": r[3] or "", "year": r[4] or "", "type": r[5] or "",
                 "rating_kp": r[6], "role": r[7] or ""} for r in rows]
    except Exception:
        return []

async def _refresh_person_posters(staff_id: str) -> None:
    """Дозаполнить постеры/годы/типы работ из каталога (локально, без КП).
    Каталог пополняется по мере открытия тайтлов — при следующих заходах
    на страницу человека обложки появляются сами."""
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT kp_id FROM kp_person_films "
                            "WHERE staff_id=? AND (poster='' OR poster IS NULL)",
                            (staff_id,)).fetchall()
        conn.close()
    except Exception:
        return
    if not rows:
        return
    try:
        recs = await catalog_get_by_items([{"kinopoiskId": r[0]} for r in rows])
    except Exception:
        recs = None
    updates = []
    for rec in (recs or []):
        kp = str(rec.get("kinopoiskId") or "")
        if kp and rec.get("poster"):
            updates.append((rec.get("poster") or "", str(rec.get("year") or ""),
                            rec.get("type") or "", kp, staff_id))
    if not updates:
        return

    def write():
        try:
            conn = sqlite3.connect(DB_PATH, timeout=15)
            conn.execute("PRAGMA busy_timeout=10000")
            conn.executemany(
                "UPDATE kp_person_films SET poster=?, year=?, type=? "
                "WHERE kp_id=? AND staff_id=? AND (poster='' OR poster IS NULL)",
                updates)
            conn.commit(); conn.close()
        except Exception:
            pass

    await asyncio.to_thread(write)

async def _sync_person_films(staff_id: str, films: list) -> int:
    """Полная фильмография в kp_person_films (НЕ в kp_title_staff —
    та таблица теперь только для составов тайтлов)."""
    enriched: dict[str, dict] = {}
    try:
        recs = await catalog_get_by_items(
            [{"kinopoiskId": str(f.get("filmId") or "")} for f in films if f.get("filmId")])
        for rec in (recs or []):
            kp = str(rec.get("kinopoiskId") or "")
            if kp:
                enriched[kp] = rec
    except Exception:
        enriched = {}

    def write() -> int:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute("PRAGMA busy_timeout=10000")
        n = 0
        try:
            conn.execute("DELETE FROM kp_person_films WHERE staff_id=?", (str(staff_id),))
            for f in films:
                fid = str(f.get("filmId") or "").strip()
                if not fid:
                    continue
                rec = enriched.get(fid) or {}
                conn.execute("INSERT OR REPLACE INTO kp_person_films "
                             "(staff_id, kp_id, profession_key, title, poster, year, type, rating_kp, role) "
                             "VALUES(?,?,?,?,?,?,?,?,?)",
                             (str(staff_id), fid, f.get("professionKey") or "ACTOR",
                              rec.get("title") or f.get("nameRu") or f.get("nameEn") or "",
                              rec.get("poster") or "", str(rec.get("year") or ""),
                              rec.get("type") or "",
                              f.get("rating") if f.get("rating") is not None else rec.get("rating_kp"),
                              f.get("description") or ""))
                n += 1
            conn.execute("UPDATE kp_staff SET films_synced=1, updated_at=? WHERE staff_id=?",
                         (time.time(), str(staff_id)))
            conn.commit()
        finally:
            conn.close()
        return n

    added = await asyncio.to_thread(write)
    logger.info("[staff] фильмография %s: записано %d работ", staff_id, added)
    return added


@app.get("/api/staff/{staff_id}")
async def get_staff(staff_id: str, full: bool = Query(False)):
    """Карточка человека + тайтлы. full=1 (страница человека, не ховер-карточка)
    синхронизирует ПОЛНУЮ фильмографию одним запросом /api/v1/staff/{id}."""
    staff_id = str(staff_id).strip()
    if not staff_id.isdigit():
        raise HTTPException(400, "Некорректный ID")

    staff_data = await asyncio.to_thread(_person_row_sync, staff_id)
    fresh = None
    if staff_data is None:
        fresh = await kp_provider.staff_details(staff_id)
        if not fresh:
            raise HTTPException(404, "Человек не найден")
        staff_data = fresh
        staff_data["films_synced"] = 0
        await asyncio.to_thread(_save_person_row, staff_id, fresh)

    if full and not staff_data.get("films_synced"):
        if fresh is None:
            fresh = await kp_provider.staff_details(staff_id)
        if fresh is not None:
            # бедная карточка (нет дат/биографии) — пополняем из свежего ответа;
            # заполненную (в т.ч. руками в админке) не трогаем
            if not (staff_data.get("birthDate") or (staff_data.get("facts") or {}).get("biography")):
                for k in ("nameRu", "nameEn", "posterUrl", "profession", "birthDate", "deathDate"):
                    if fresh.get(k):
                        staff_data[k] = fresh[k]
                fct = dict(staff_data.get("facts") or {})
                if fresh.get("growth"): fct["growth"] = fresh["growth"]
                if fresh.get("birthPlace"): fct["birthPlace"] = fresh["birthPlace"]
                if fresh.get("facts"): fct["biography"] = fresh["facts"]
                staff_data["facts"] = fct
                await asyncio.to_thread(_save_person_row, staff_id, fresh)
            films = fresh.get("films") or []
            if films:
                await _sync_person_films(staff_id, films)
            else:
                await asyncio.to_thread(_mark_person_films_synced, staff_id)
    if full:
        await _refresh_person_posters(staff_id)
    titles = await asyncio.to_thread(_person_titles_sync, staff_id)
    staff_data.pop("films_synced", None)
    return {**staff_data, "titles": titles}

# ==================== ПРОКСИ ПЛЕЕРА ТРЕЙЛЕРА КП ====================
# widgets.kinopoisk.ru не даёт встроить себя напрямую (X-Frame-Options).
# Отдаём его страницу со своего домена; скрипты/стили виджета грузятся
# с kinopoisk через <base>. Если КП изменит виджет и прокси сломается —
# трейлер всегда можно задать вручную в админке (YouTube-ссылкой).

@app.get("/api/kp-widget")
async def kp_widget_proxy(url: str = Query(...)):
    if not url.startswith("https://widgets.kinopoisk.ru/"):
        raise HTTPException(400, "Разрешён только widgets.kinopoisk.ru")
    client = await _get_http_client()
    try:
        r = await client.get(url, headers={
            "Referer": "https://www.kinopoisk.ru/",
            "Accept-Language": "ru-RU,ru;q=0.9",
        })
        r.raise_for_status()
    except Exception as e:
        logger.warning("[kp-widget] fetch failed: %s", e)
        raise HTTPException(502, "Не удалось загрузить плеер Кинопоиска")
    text = r.text
    if "<base" not in text:
        inject = '<base href="https://widgets.kinopoisk.ru/">'
        if "<head>" in text:
            text = text.replace("<head>", "<head>" + inject, 1)
        else:
            text = re.sub(r"<head\b", "<head>" + inject, text, count=1)
    return HTMLResponse(text, headers={"Cache-Control": "no-store"})

# ==================== СЛУЧАЙНЫЙ ТАЙТЛ ====================
@app.get("/api/random")
async def api_random(exclude: str = Query(""), types: str = Query(""),
                     year_from: int = Query(0), year_to: int = Query(0),
                     rating: float = Query(0)):
    """Случайный тайтл из каталога с фильтрами: types='movie,series,anime'
    (пусто/'all' = любые), диапазон годов, минимальный рейтинг (любой из
    КП/IMDb/TMDB)."""
    tlist = [t.strip().lower() for t in (types or '').split(',') if t.strip()]
    if not tlist or tlist == ['all']:
        tlist = []
    items = await catalog_random_filtered(tlist, exclude_id=(exclude or None),
                                          year_from=year_from, year_to=year_to,
                                          min_rating=rating)
    return items[0] if items else {}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8001")))