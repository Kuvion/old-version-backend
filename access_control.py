"""
access_control.py — система доступа по индивидуальным кодам.

Хранение: access_codes.json (отдельный файл, добавь его в .gitignore!)
{
  "enabled": true,
  "codes": [ {"hash": "...", "label": "Вася", "active": true,
              "created_at": 1710000000.0, "bound_to": null, "used_at": null} ]
}
Сам код в файле НЕ хранится (только SHA-256): увидеть его можно один раз при
создании/выдаче. Отзыв кода или удаление мгновенно блокирует пользователя,
но аккаунт, библиотека и история сохраняются.
"""
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from typing import Any

CODES_FILE = os.getenv('ACCESS_CODES_FILE', 'access_codes.json')
DB_PATH = os.getenv('DB_PATH', 'cache.db')
_LOCK = threading.Lock()
_cache: dict[str, Any] = {'mtime': -1.0, 'doc': None}

_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'


def _h(value: str) -> str:
    return hashlib.sha256(str(value).strip().encode()).hexdigest()


def _load() -> dict:
    with _LOCK:
        try:
            mtime = os.path.getmtime(CODES_FILE)
        except OSError:
            mtime = -1.0
        if _cache['doc'] is None or mtime != _cache['mtime']:
            try:
                with open(CODES_FILE, encoding='utf-8') as f:
                    doc = json.load(f) or {}
            except Exception:
                doc = {}
            doc.setdefault('enabled', False)
            doc.setdefault('codes', [])
            _cache['doc'] = doc
            _cache['mtime'] = mtime
        return _cache['doc']


def _save(doc: dict):
    with _LOCK:
        tmp = CODES_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CODES_FILE)
        _cache['doc'] = doc
        _cache['mtime'] = os.path.getmtime(CODES_FILE)


# ---------- политика ----------
def policy_enabled() -> bool:
    return bool(_load().get('enabled'))


def set_policy(enabled: bool) -> None:
    doc = _load()
    doc['enabled'] = bool(enabled)
    _save(doc)


# ---------- коды ----------
def generate_code_text() -> str:
    # 5+5 символов из 32-буквенного алфавита = 2^50 вариантов: хэши в
    # access_codes.json без соли, и при утечке файла (бэкапы его включают!)
    # 8-символьный код (2^40) перебирается на GPU за минуты, а
    # 10-символьный — десятки часов. Старые 8-символьные коды продолжают
    # работать: длина на проверку хэша не влияет.
    part = lambda n: ''.join(secrets.choice(_ALPHABET) for _ in range(n))
    return f'{part(5)}-{part(5)}'


def add_code(label: str, code_text: str | None = None) -> dict:
    """Создаёт код. Возвращает запись с plaintext ОДИН раз для показа админу."""
    text = (code_text or generate_code_text()).strip()
    doc = _load()
    h = _h(text)
    if any(e.get('hash') == h for e in doc['codes']):
        raise ValueError('Такой код уже существует')
    entry = {'hash': h, 'label': str(label or '').strip()[:64],
             'active': True, 'created_at': time.time(),
             'bound_to': None, 'used_at': None}
    doc['codes'].append(entry)
    _save(doc)
    return {**entry, 'plaintext': text}


def _find_by_hash(doc: dict, code_text: str):
    h = _h(code_text)
    for e in doc['codes']:
        if e.get('hash') == h:
            return e
    return None


def validate_for_register(code_text: str) -> tuple[bool, str]:
    if not policy_enabled():
        return True, ''
    doc = _load()
    e = _find_by_hash(doc, code_text)
    if e is None:
        return False, 'Неверный код доступа'
    if not e.get('active'):
        return False, 'Этот код был отозван'
    if e.get('bound_to'):
        return False, 'Этот код уже использован'
    return True, ''


def bind_code(code_text: str, username: str) -> bool:
    doc = _load()
    e = _find_by_hash(doc, code_text)
    if e is None or not e.get('active') or e.get('bound_to'):
        return False
    e['bound_to'] = str(username)
    e['used_at'] = time.time()
    _save(doc)
    return True


def validate_for_login(username: str, code_text: str) -> tuple[bool, str]:
    if not policy_enabled():
        return True, ''
    doc = _load()
    e = _find_by_hash(doc, code_text)
    if e is None:
        return False, 'Неверный код доступа'
    owner = e.get('bound_to')
    if owner and owner != username:
        return False, 'Этот код принадлежит другому аккаунту'
    if owner is None and username:
        # код ещё не привязан: разрешаем вход и привязываем к этому аккаунту
        if e.get('active'):
            e['bound_to'] = str(username); e['used_at'] = time.time()
            _save(doc)
            return True, ''
        return False, 'Этот код был отозван'
    if not e.get('active'):
        return False, 'Код отозван администратором'
    return True, ''


def check_access(username: str) -> str:
    """'ok' | 'no_code' (=отозван/удалён) | 'off'.
    ФИКС: раньше возвращался статус ПЕРВОГО найденного кода пользователя.
    issue_new_code_for_user гасит старый код (active=False) и дописывает
    новый в конец списка — старый оказывался первым, и пользователь
    оставался заблокированным даже с валидным новым кодом. Теперь 'ok'
    возвращается, если активен ХОТЯ БЫ один из его кодов."""
    if not policy_enabled():
        return 'off'
    doc = _load()
    for e in doc['codes']:
        if e.get('bound_to') == str(username) and e.get('active'):
            return 'ok'
    return 'no_code'


def list_codes() -> list[dict]:
    out = []
    for e in _load()['codes']:
        out.append({'hash': e['hash'], 'label': e.get('label', ''), 'active': bool(e.get('active')),
                    'created_at': e.get('created_at'), 'used_at': e.get('used_at'),
                    'bound_to': e.get('bound_to'),
                    'hash_short': e['hash'][:10]})
    return out


def set_code_active(code_hash: str, active: bool) -> bool:
    doc = _load()
    for e in doc['codes']:
        if e['hash'] == code_hash:
            e['active'] = bool(active)
            _save(doc)
            return True
    return False


def delete_code(code_hash: str) -> bool:
    doc = _load()
    before = len(doc['codes'])
    doc['codes'] = [e for e in doc['codes'] if e['hash'] != code_hash]
    if len(doc['codes']) != before:
        _save(doc)
        return True
    return False


def issue_new_code_for_user(username: str) -> dict | None:
    """Генерирует новый код и привязывает к аккаунту (старые коды этого юзера гасятся)."""
    doc = _load()
    text = generate_code_text()
    existing = {e.get('hash') for e in doc['codes']}
    for _ in range(10):
        if _h(text) not in existing:
            break
        text = generate_code_text()
    for e in doc['codes']:
        if e.get('bound_to') == username:
            e['active'] = False
    entry = {'hash': _h(text), 'label': f'reissue:{username}', 'active': True,
             'created_at': time.time(), 'bound_to': username, 'used_at': time.time()}
    doc['codes'].append(entry)
    _save(doc)
    return {'plaintext': text, 'hash': entry['hash'], 'label': entry['label'],
            'bound_to': username}


# ---------- БД: пользователи, логины ----------
def _db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute('PRAGMA busy_timeout=10000')
    return conn


def init_db_tables():
    conn = _db()
    conn.execute('''CREATE TABLE IF NOT EXISTS access_logins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT, ts REAL, ip TEXT, ua TEXT, ok INTEGER, reason TEXT)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_access_logins_ts ON access_logins(ts)')
    # ФИКС: main.py импортирует этот модуль ДО своего init_db(), поэтому на
    # СВЕЖЕЙ БД таблицы users ещё не было, и ALTER ниже падал с
    # "no such table: users", роняя импорт всего приложения. Создаём таблицу
    # сами (идемпотентно, схема совпадает с main.init_db), ALTER оборачиваем
    # в try — миграция не должна ломать старт. Заодно добавляем is_banned.
    conn.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
        salt TEXT NOT NULL, created_at REAL NOT NULL)''')
    conn.commit()
    cols = {r[1] for r in conn.execute('PRAGMA table_info(users)').fetchall()}
    for col, ddl in (('last_login', 'REAL'), ('last_ip', 'TEXT'), ('last_ua', 'TEXT'),
                     ('is_banned', 'INTEGER NOT NULL DEFAULT 0'),
                     ('ban_reason', "TEXT DEFAULT ''")):
        if col not in cols:
            try:
                conn.execute(f'ALTER TABLE users ADD COLUMN {col} {ddl}')
            except sqlite3.Error:
                pass
    conn.commit()
    conn.close()


init_db_tables()


def record_login(username: str, ip: str, ua: str, ok: bool, reason: str = ''):
    conn = _db()
    conn.execute('INSERT INTO access_logins(username,ts,ip,ua,ok,reason) VALUES(?,?,?,?,?,?)',
                 (str(username)[:64], time.time(), str(ip)[:64], str(ua)[:256], int(bool(ok)), str(reason)[:128]))
    if ok:
        conn.execute('UPDATE users SET last_login=?, last_ip=?, last_ua=? WHERE username=?',
                     (time.time(), str(ip)[:64], str(ua)[:256], username))
    conn.commit(); conn.close()


def list_users() -> list[dict]:
    # ФИКС: показывать АКТИВНЫЙ код пользователя (раньше брались
    # произвольные — после перевыпуска светился ярлык старого). Плюс
    # счётчики библиотеки/истории и статус блокировки.
    doc_codes: dict[str, dict] = {}
    for e in _load()['codes']:
        u = e.get('bound_to') or ''
        if not u:
            continue
        cur = doc_codes.get(u)
        if cur is None or (e.get('active') and not cur.get('active')):
            doc_codes[u] = e
    conn = _db()
    rows = conn.execute('''SELECT u.id,u.username,u.created_at,u.last_login,u.last_ip,u.last_ua,
                                  u.is_banned,u.ban_reason
                           FROM users u ORDER BY u.created_at DESC''').fetchall()
    counts: dict[int, dict] = {}
    try:
        for uid, lib, hist, prog in conn.execute(
                'SELECT user_id, library_json, history_json, progress_json FROM user_state'):
            try:
                l = json.loads(lib or '{}')
                counts[uid] = {
                    'favorites': len(l.get('favorites') or {}),
                    'watching': len(l.get('watching') or {}),
                    'planned': len(l.get('planned') or {}),
                    'watched': len(l.get('watched') or {}),
                    'history': len(json.loads(hist or '[]') or []),
                    'progress': len(json.loads(prog or '{}') or {}),
                }
            except Exception:
                counts[uid] = {}
    except Exception:
        pass
    conn.close()
    out = []
    for uid, name, created, last, ip, ua, banned, ban_reason in rows:
        e = doc_codes.get(name)
        status = 'off'
        if policy_enabled():
            status = 'ok' if (e and e.get('active')) else 'revoked'
        out.append({'id': uid, 'username': name, 'created_at': created,
                    'last_login': last, 'last_ip': ip, 'last_ua': ua,
                    'code_label': (e or {}).get('label', ''),
                    'code_status': status,
                    'banned': bool(banned), 'ban_reason': ban_reason or '',
                    'stats': counts.get(uid, {})})
    return out


def recent_logins(limit: int = 60) -> list[dict]:
    conn = _db()
    rows = conn.execute('SELECT username,ts,ip,ua,ok,reason FROM access_logins '
                        'ORDER BY ts DESC LIMIT ?', (int(limit),)).fetchall()
    conn.close()
    return [{'username': r[0], 'ts': r[1], 'ip': r[2], 'ua': r[3], 'ok': bool(r[4]), 'reason': r[5]} for r in rows]


def failed_logins_count(since_ts: float) -> int:
    """Точное число неудачных входов после since_ts — не по последним N
    записям (при брутфорсе счётчик в дашборде упирался в лимит 60)."""
    conn = _db()
    try:
        return conn.execute('SELECT COUNT(*) FROM access_logins WHERE ok=0 AND ts > ?',
                            (float(since_ts),)).fetchone()[0]
    except Exception:
        return 0
    finally:
        conn.close()


def reset_password(username: str, password: str, salt_hex: str, pwhash: str) -> bool:
    """Сброс пароля администратором. salt_hex/pwhash считает main.py (единая функция хэша)."""
    conn = _db()
    cur = conn.execute('UPDATE users SET password_hash=?, salt=? WHERE username=?',
                       (pwhash, salt_hex, username))
    conn.commit()
    affected = cur.rowcount
    # после сброса пароля выкидываем все активные сессии этого пользователя
    conn.execute('DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)', (username,))
    conn.commit(); conn.close()
    return affected > 0


def unbind_user_codes(username: str) -> int:
    """Освобождает все коды пользователя (снимает привязку — коды можно
    выдавать заново другим людям). Используется при удалении пользователя."""
    doc = _load()
    n = 0
    for e in doc['codes']:
        if e.get('bound_to') == str(username):
            e['bound_to'] = None
            e['used_at'] = None
            n += 1
    if n:
        _save(doc)
    return n