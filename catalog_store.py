"""
catalog_store.py — отдельное SQLite-хранилище каталога тайтлов.

В catalog.db лежит ТОЛЬКО каталог. Аккаунты, сессии, кэш запросов и учёт
лимитов API живут в cache.db. Благодаря этому каталог можно копировать,
бэкапить и наполнять скриптом build_catalog.py прямо во время работы сайта:
сервер читает каталог с диска на каждый поиск и видит новые записи без
перезапуска.
"""
import asyncio
import json
import os
import re
import sqlite3
import threading
import time
import random
import zlib
import logging
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

CATALOG_DB_PATH = os.getenv('CATALOG_DB_PATH', 'catalog.db')
LEGACY_JSON_PATH = os.getenv('TITLE_CATALOG_PATH', 'title_catalog.json')

_WRITE_LOCK = threading.Lock()

_FIELDS = (
    'canonical_id', 'kinopoisk_id', 'imdb_id', 'tmdb_id', 'kodik_id', 'kodik_link',
    'anilibria_id', 'anilibria_alias', 'title', 'original_title', 'alternative_titles',
    'year', 'type', 'genres', 'countries', 'poster', 'cover', 'description',
    'short_description', 'rating_kp', 'rating_imdb', 'rating_tmdb', 'vote_count_tmdb',
    'sources', 'updated_at', 'title_norm', 'search_blob',
)
_JSON_FIELDS = ('alternative_titles', 'genres', 'countries', 'sources')


def normalize_title(value: str) -> str:
    return re.sub(r'[^\wа-яА-ЯёЁ]', '', (value or '').lower())


def _trigrams(s: str) -> set[str]:
    """Множество символьных 3-грамм нормализованной строки, с граничными
    маркерами (как в pg_trgm), чтобы короткие слова/префиксы тоже давали
    хотя бы одну триграмму и совпадения по началу слова весили больше."""
    if not s:
        return set()
    padded = '\x02\x02' + s + '\x03'
    if len(padded) < 3:
        return {padded}
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


def _record_trigrams(rec: dict) -> set[str]:
    """Триграммы всех названий записи (основное + оригинальное + альт.),
    которые пойдут в индекс title_trigrams для этой записи."""
    names = set()
    for n in [rec.get('title'), rec.get('original_title'), *(rec.get('alternative_titles') or [])]:
        n = normalize_title(n or '')
        if n:
            names.add(n)
    trigrams: set[str] = set()
    for n in names:
        trigrams |= _trigrams(n)
    return trigrams


def _id_bucket(canonical_id: str) -> int:
    return zlib.crc32(canonical_id.encode('utf-8')) & 0xFFFF


def _write_trigrams(conn, canonical_id: str, rec: dict):
    conn.execute('DELETE FROM title_trigrams WHERE canonical_id=?', (canonical_id,))
    tris = _record_trigrams(rec)
    if tris:
        bucket = _id_bucket(canonical_id)
        conn.executemany(
            'INSERT OR IGNORE INTO title_trigrams (trigram, bucket, canonical_id) VALUES (?, ?, ?)',
            [(t, bucket, canonical_id) for t in tris])


def coarse_type(item_or_type) -> str:
    """Грубая категория тайтла для склейки результатов разных источников.
    ВАЖНО: у Кинопоиска аниме и мультфильмы — ЖАНРЫ, а не типы (типы только
    «фильм»/«сериал»). Для dict-входа категория считается по типу И жанрам:
    запись с типом «Фильм» и жанром «аниме» — это аниме."""
    if isinstance(item_or_type, dict):
        raw = item_or_type.get('type', '')
        genres = item_or_type.get('genres') or []
    else:
        raw = item_or_type or ''
        genres = []
    if isinstance(genres, str):
        genres = [genres]
    t = str(raw).lower()
    gparts = []
    for g in genres:
        if isinstance(g, dict):
            g = g.get('genre') or g.get('name') or ''
        s = str(g or '').strip().lower()
        if s:
            gparts.append(s)
    gl = ' '.join(gparts)
    if not t and not gl:
        return 'other'
    if 'аним' in t or t == 'anime' or 'аниме' in gl:
        return 'anime'
    if 'мульт' in t or t in ('cartoon', 'animated', 'animated-series', 'animated-movie') or 'мульт' in gl:
        return 'cartoon'
    if 'сериал' in t or t in ('tv-series', 'tv-show', 'tvseries', 'series', 'mini-series', 'miniseries'):
        return 'series'
    if 'фильм' in t or t in ('movie', 'film'):
        return 'movie'
    return 'other'

def catalog_display_type(item: dict) -> str:
    """Человекочитаемая категория карточки при ВЫДАЧЕ из каталога — по типу
    И жанрам. Карточка получает «Аниме»/«Мультфильм»/«Сериал»/«Фильм» и,
    значит, правильную ссылку (/anime/<id>/ и т.д.). В БД ничего не меняет."""
    raw = str((item or {}).get('type') or '')
    cat = coarse_type(item)
    if cat == 'anime':
        return 'Аниме'
    if cat == 'cartoon':
        t = raw.lower()
        return 'Мультсериал' if ('сериал' in t or t in ('tv', 'tv-series', 'tvseries',
                                                        'series', 'mini-series', 'miniseries')) else 'Мультфильм'
    if cat == 'series':
        return 'Сериал'
    if cat == 'movie':
        return 'Фильм'
    return raw

def _connect():
    conn = sqlite3.connect(CATALOG_DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row  # строки теперь доступны по имени колонки
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=10000')
    return conn


def _year_value(value):
    try:
        return int(str(value)[:4]) if value else None
    except (TypeError, ValueError):
        return None


def _years_compatible(a, b) -> bool:
    ya, yb = _year_value(a), _year_value(b)
    if ya is None or yb is None:
        return True
    return abs(ya - yb) <= 1


def _types_compatible(a, b) -> bool:
    """Категории совместимы для слияния записей: 'other' совместим со всем,
    аниме и мультики — друг с другом (КП помечает аниме жанром «аниме»,
    TMDB тот же контент — жанром «мультфильм»; это один тайтл с разных
    источников, не давай им плодить дубли). Принимает и строки, и записи."""
    ta, tb = coarse_type(a), coarse_type(b)
    if ta == 'other' or tb == 'other' or ta == tb:
        return True
    return {ta, tb} <= {'anime', 'cartoon'}


def _as_float(value):
    if value in (None, ''):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def init_catalog_db():
    conn = _connect()
    conn.execute('''CREATE TABLE IF NOT EXISTS title_catalog (
        canonical_id TEXT PRIMARY KEY,
        kinopoisk_id TEXT, imdb_id TEXT, tmdb_id TEXT,
        kodik_id TEXT, kodik_link TEXT, anilibria_id TEXT, anilibria_alias TEXT,
        title TEXT NOT NULL, original_title TEXT,
        alternative_titles TEXT NOT NULL DEFAULT '[]',
        year TEXT, type TEXT,
        genres TEXT NOT NULL DEFAULT '[]',
        countries TEXT NOT NULL DEFAULT '[]',
        poster TEXT, cover TEXT, description TEXT, short_description TEXT,
        rating_kp REAL, rating_imdb REAL, rating_tmdb REAL,
        vote_count_tmdb INTEGER NOT NULL DEFAULT 0,
        sources TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL,
        title_norm TEXT NOT NULL DEFAULT '',
        search_blob TEXT NOT NULL DEFAULT ''
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_kp ON title_catalog(kinopoisk_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_imdb ON title_catalog(imdb_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_tmdb ON title_catalog(tmdb_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_kodik ON title_catalog(kodik_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_ani ON title_catalog(anilibria_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_title ON title_catalog(title_norm)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cat_blob ON title_catalog(search_blob)')
    # Триграммный индекс для поиска с опечатками, устойчивого к масштабу
    # каталога (сотни тысяч/миллионы записей) — поиск идёт по индексу,
    # а не полным сканом title_catalog.
    # trigram — ведущая колонка составного PRIMARY KEY => по ней уже есть
    # встроенный B-tree индекс, отдельный CREATE INDEX не нужен.
    # bucket — деterministic-псевдослучайный хеш canonical_id (crc32 % 65536),
    # стоит В КЛЮЧЕ перед canonical_id. Важно для ограничения выборки (posting
    # list capping) в поиске: без него "LIMIT N" на партицию одной триграммы
    # физически берёт N записей с ЛЕКСИКОГРАФИЧЕСКИ МЕНЬШИМ canonical_id (так
    # устроено хранение WITHOUT ROWID таблицы, отсортированной по ключу) —
    # а id Кинопоиска коррелируют с датой добавления фильма в их базу, поэтому
    # такое ограничение систематически резало бы новые/недавно добавленные
    # тайтлы на частых триграммах. bucket превращает выборку в равномерную по
    # всему пространству id, а не смещённую.
    conn.execute('''CREATE TABLE IF NOT EXISTS title_trigrams (
        trigram TEXT NOT NULL,
        bucket INTEGER NOT NULL,
        canonical_id TEXT NOT NULL,
        PRIMARY KEY (trigram, bucket, canonical_id)
    ) WITHOUT ROWID''')
    # Нужен для быстрого DELETE ... WHERE canonical_id=? при апдейте записи
    # (иначе это был бы полный скан таблицы триграмм на каждый upsert —
    # canonical_id не является ведущей колонкой первичного ключа выше).
    conn.execute('CREATE INDEX IF NOT EXISTS idx_trigram_canonical ON title_trigrams(canonical_id)')
    conn.commit()
    conn.close()
    _migrate_legacy_json()


def _migrate_legacy_json():
    """Однократный перенос старого title_catalog.json в catalog.db."""
    if not os.path.exists(LEGACY_JSON_PATH):
        return
    conn = _connect()
    try:
        count = conn.execute('SELECT COUNT(*) FROM title_catalog').fetchone()[0]
    finally:
        conn.close()
    if count > 0:
        return
    try:
        with open(LEGACY_JSON_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return
    if not isinstance(data, list):
        return
    items = []
    for rec in data:
        if not isinstance(rec, dict) or not rec.get('title'):
            continue
        items.append({
            'kinopoiskId': rec.get('kinopoiskId') or '',
            'imdbId': rec.get('imdbId') or '',
            'tmdbId': rec.get('tmdbId') or '',
            'kodikId': rec.get('kodikId') or '',
            'kodikLink': rec.get('kodikLink') or '',
            'anilibriaId': rec.get('anilibriaId') or '',
            'anilibriaAlias': rec.get('anilibriaAlias') or '',
            'title': rec.get('title') or '',
            'original_title': rec.get('originalTitle') or '',
            'alternative_titles': rec.get('alternativeTitles') or [],
            'year': rec.get('year') or '',
            'type': rec.get('type') or '',
            'genres': rec.get('genres') or [],
            'countries': rec.get('countries') or [],
            'poster': rec.get('tmdbPoster') or rec.get('poster') or '',
            'cover': rec.get('backdrop') or rec.get('cover') or '',
            'description': rec.get('description') or '',
            'shortDescription': rec.get('shortDescription') or '',
            'rating_kp': rec.get('rating_kp'),
            'rating_imdb': rec.get('rating_imdb'),
            'rating_tmdb': rec.get('rating_tmdb'),
            'vote_count_tmdb': rec.get('vote_count_tmdb') or 0,
            'sources': rec.get('sources') or {},
        })
    if items:
        catalog_upsert_sync(items)
        print(f'[catalog] импортировано {len(items)} записей из {LEGACY_JSON_PATH} -> {CATALOG_DB_PATH}')


def _item_to_record(item: dict) -> dict | None:
    title = str(item.get('title') or '').strip()
    if not title:
        return None
    sources = item.get('sources') if isinstance(item.get('sources'), dict) else {}
    kodik_src = sources.get('kodik') if isinstance(sources.get('kodik'), dict) else {}
    ani_src = sources.get('anilibria') if isinstance(sources.get('anilibria'), dict) else {}
    kp_src = sources.get('kinopoisk') if isinstance(sources.get('kinopoisk'), dict) else {}

    kp = str(item.get('kinopoiskId') or kp_src.get('id') or '').strip()
    imdb = str(item.get('imdbId') or '').strip()
    tmdb = str(item.get('tmdbId') or '').strip()
    kodik_id = str(item.get('kodikId') or kodik_src.get('id') or '').strip()
    kodik_link = str(item.get('kodikLink') or kodik_src.get('link') or '').strip()
    ani_id = str(item.get('anilibriaId') or ani_src.get('id') or '').strip()
    ani_alias = str(item.get('anilibriaAlias') or ani_src.get('alias') or '').strip()

    alts = []
    for value in [title, item.get('original_title'), item.get('originalTitle'),
                  *(item.get('alternative_titles') or []), *(item.get('alternativeTitles') or [])]:
        value = str(value or '').strip()
        if value and value not in alts:
            alts.append(value)

    if kp:
        canonical = f'kp:{kp}'
    elif imdb:
        canonical = f'imdb:{imdb}'
    elif tmdb:
        canonical = f'tmdb:{tmdb}'
    elif kodik_id:
        canonical = f'kodik:{kodik_id}'
    elif ani_id:
        canonical = f'anilibria:{ani_id}'
    else:
        canonical = f"title:{normalize_title(title)}:{str(item.get('year') or '')}"

    return {
        'canonical_id': canonical,
        'kinopoisk_id': kp, 'imdb_id': imdb, 'tmdb_id': tmdb,
        'kodik_id': kodik_id, 'kodik_link': kodik_link,
        'anilibria_id': ani_id, 'anilibria_alias': ani_alias,
        'title': title,
        'original_title': str(item.get('original_title') or '').strip(),
        'alternative_titles': alts[:100],
        'year': str(item.get('year') or ''),
        'type': str(item.get('type') or ''),
        'genres': [str(g) for g in (item.get('genres') or []) if g][:50],
        'countries': [str(c) for c in (item.get('countries') or []) if c][:50],
        'poster': str(item.get('poster') or ''),
        'cover': str(item.get('cover') or item.get('backdrop') or ''),
        'description': str(item.get('description') or ''),
        'short_description': str(item.get('shortDescription') or item.get('short_description') or ''),
        'rating_kp': _as_float(item.get('rating_kp', item.get('rating'))),
        'rating_imdb': _as_float(item.get('rating_imdb')),
        'rating_tmdb': _as_float(item.get('rating_tmdb')),
        'vote_count_tmdb': int(item.get('vote_count_tmdb') or 0),
        'sources': sources,
        'updated_at': time.time(),
        'title_norm': normalize_title(title),
        'search_blob': normalize_title(' '.join(alts)),
    }


def _row_to_record(row) -> dict:
    rec = dict(zip(_FIELDS, row))
    for field in _JSON_FIELDS:
        try:
            v = json.loads(rec.get(field) or ('[]' if field != 'sources' else '{}'))
            # Автопочинка двойного JSON-кодирования (баг редактирования жанров):
            # если после первого json.loads получилась СТРОКА, начинающаяся с '[' —
            # это дважды закодированный массив, разворачиваем ещё раз
            if isinstance(v, str) and v.strip().startswith('['):
                try:
                    v = json.loads(v)
                except Exception:
                    pass
            if not isinstance(v, (list, dict)):
                v = [] if field != 'sources' else {}
            rec[field] = v
        except Exception:
            rec[field] = [] if field != 'sources' else {}
    return rec


def _encode_record(rec: dict) -> tuple:
    values = []
    for field in _FIELDS:
        value = rec.get(field)
        if field in _JSON_FIELDS:
            if field == 'sources':
                value = json.dumps(value or {}, ensure_ascii=False)
            else:
                value = json.dumps(value or [], ensure_ascii=False)
        values.append(value)
    return tuple(values)


def _merge_records(old: dict, new: dict) -> dict:
    out = dict(old)
    for key in ('kinopoisk_id', 'imdb_id', 'tmdb_id', 'kodik_id', 'kodik_link',
                'anilibria_id', 'anilibria_alias', 'title', 'original_title',
                'year', 'type', 'poster', 'cover'):
        if new.get(key) and not out.get(key):
            out[key] = new[key]
    for key in ('description', 'short_description'):
        if new.get(key) and len(str(new[key])) > len(str(out.get(key) or '')):
            out[key] = new[key]

    for key in ('alternative_titles', 'genres', 'countries'):
        merged = list(out.get(key) or [])
        for value in new.get(key) or []:
            if value and value not in merged:
                merged.append(value)
        out[key] = merged[:100 if key == 'alternative_titles' else 50]

    old_sources = out.get('sources') if isinstance(out.get('sources'), dict) else {}
    new_sources = new.get('sources') if isinstance(new.get('sources'), dict) else {}
    merged_sources = dict(old_sources)
    for source, value in new_sources.items():
        if isinstance(value, dict) and isinstance(merged_sources.get(source), dict):
            merged_sources[source] = {**merged_sources[source], **{k: v for k, v in value.items() if v not in (None, '', [])}}
        elif value not in (None, '', [], {}):
            merged_sources[source] = value
    out['sources'] = merged_sources

    for key in ('rating_kp', 'rating_imdb', 'rating_tmdb'):
        if new.get(key) is not None:
            out[key] = new[key]
    if (new.get('vote_count_tmdb') or 0) > (out.get('vote_count_tmdb') or 0):
        out['vote_count_tmdb'] = new['vote_count_tmdb']

    alts = list(out.get('alternative_titles') or [])
    if out.get('title') and out['title'] not in alts:
        alts.insert(0, out['title'])
    out['alternative_titles'] = alts
    out['title_norm'] = normalize_title(out.get('title') or '')
    out['search_blob'] = normalize_title(' '.join(alts))
    out['updated_at'] = time.time()
    return out


def _find_existing(conn, rec: dict):
    # 0) Прямое совпадение по самому canonical_id. Нужно в первую очередь для
    # "синтетического" id (когда нет ни одного внешнего id и id строится как
    # title:нормализованное_название:год) — это ДЕТЕРМИНИРОВАННЫЙ ключ, и если
    # строка совпала, это гарантированно та же запись, независимо от проверки
    # совместимости года/типа ниже (та проверка нужна только для СЛИЯНИЯ разных
    # записей по похожему названию, а не для случая, когда ключ и так идентичен).
    # Без этой проверки был баг: если у двух записей с одинаковым названием+годом
    # расходился тип, шаг 2 отказывался признавать совпадение — и код пытался
    # ВСТАВИТЬ строку с уже существующим canonical_id, что падало с
    # "UNIQUE constraint failed: title_catalog.canonical_id" и роняло весь батч.
    row = conn.execute('SELECT * FROM title_catalog WHERE canonical_id=? LIMIT 1', (rec['canonical_id'],)).fetchone()
    if row is not None:
        return row
    # 1) Совпадение по внешнему ID — самое надёжное, мержим без условий.
    for field in ('kinopoisk_id', 'imdb_id', 'tmdb_id', 'kodik_id', 'anilibria_id'):
        value = rec.get(field)
        if value:
            row = conn.execute(f'SELECT * FROM title_catalog WHERE {field}=? LIMIT 1', (value,)).fetchone()
            if row is not None:
                return row
    # 2) Совпадение по названию/алиасу — только при совместимых годе и типе.
    for name in rec['alternative_titles'][:6]:
        n = normalize_title(name)
        if not n:
            continue
        row = conn.execute('SELECT * FROM title_catalog WHERE title_norm=? LIMIT 1', (n,)).fetchone()
        if row is not None:
            old = _row_to_record(row)
            if _years_compatible(old['year'], rec['year']) and _types_compatible(old, rec):
                return row
    return None


def catalog_upsert_sync(items: list[dict]):
    records = []
    for item in items or []:
        if isinstance(item, dict):
            rec = _item_to_record(item)
            if rec:
                records.append(rec)
    if not records:
        return
    with _WRITE_LOCK:
        conn = _connect()
        try:
            update_fields = [f for f in _FIELDS if f != 'canonical_id']
            skipped = 0
            inserted = 0
            for rec in records:
                try:
                    row = _find_existing(conn, rec)
                    if row is None:
                        conn.execute(
                            f'INSERT INTO title_catalog ({",".join(_FIELDS)}) VALUES ({",".join("?" * len(_FIELDS))})',
                            _encode_record(rec),
                        )
                        _write_trigrams(conn, rec['canonical_id'], rec)
                        inserted += 1
                    else:
                        old = _row_to_record(row)
                        merged = _merge_records(old, rec)
                        # canonical_id не меняем: клиент уже знает этот id,
                        # поэтому обновлённая карточка не придёт «второй раз».
                        conn.execute(
                            f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                            _encode_record(merged)[1:] + (old['canonical_id'],),
                        )
                        _write_trigrams(conn, old['canonical_id'], merged)
                except sqlite3.IntegrityError as exc:
                    # Страховка на случай, если _find_existing всё же не нашла
                    # запись с таким же canonical_id (в т.ч. пока не выясненные
                    # краевые случаи): не роняем ВЕСЬ батч (в одной транзакции
                    # могут быть сотни успешно обработанных записей) из-за ОДНОЙ
                    # проблемной. Пробуем долечить конфликт UPDATE'ом по её же
                    # canonical_id, а если и это не выходит — пропускаем именно
                    # эту запись и логируем, чтобы было видно, что произошло.
                    logger.warning('catalog_upsert: конфликт по canonical_id=%r (%s), пробую восстановить',
                                   rec.get('canonical_id'), exc)
                    try:
                        row = conn.execute('SELECT * FROM title_catalog WHERE canonical_id=?',
                                           (rec['canonical_id'],)).fetchone()
                        if row is not None:
                            old = _row_to_record(row)
                            merged = _merge_records(old, rec)
                            conn.execute(
                                f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                                _encode_record(merged)[1:] + (old['canonical_id'],),
                            )
                            _write_trigrams(conn, old['canonical_id'], merged)
                        else:
                            skipped += 1
                            logger.error('catalog_upsert: не удалось восстановить canonical_id=%r, запись пропущена',
                                        rec.get('canonical_id'))
                    except sqlite3.Error:
                        skipped += 1
                        logger.exception('catalog_upsert: запись canonical_id=%r пропущена после повторной ошибки',
                                         rec.get('canonical_id'))
            conn.commit()
            if skipped:
                logger.warning('catalog_upsert: пропущено записей из-за конфликтов: %d/%d', skipped, len(records))
        finally:
            conn.close()
    return inserted


def _partial_ratio(q: str, n: str) -> float:
    """Похожесть запроса на НАИЛУЧШИЙ фрагмент строки n той же длины, а не
    на n целиком. Нужно для запросов с опечаткой, которые являются началом/
    частью длинного многословного названия (например, «гари поттер» — опечатка
    и не всё название — против «гаррипоттерифилософскийкамень»): обычный
    ratio() размывается лишним хвостом названия и почти всегда даёт низкое
    значение, хотя по сути запрос — почти точное совпадение начала.
    Тот же приём, что в partial_ratio из fuzzywuzzy/rapidfuzz."""
    short, long_ = (q, n) if len(q) <= len(n) else (n, q)
    if not short:
        return 0.0
    best = 0.0
    matcher = SequenceMatcher(None, short, long_)
    for block in matcher.get_matching_blocks():
        if block.size == 0:
            continue
        start = max(0, block.b - block.a)
        window = long_[start:start + len(short)]
        if not window:
            continue
        best = max(best, SequenceMatcher(None, short, window).ratio())
        if best >= 0.999:
            break
    return best


def _name_score(q: str, n: str) -> int:
    """Релевантность одного названия относительно нормализованного запроса.
    100/94/88/78 — точное/префикс/подстрока/обратная подстрока (как раньше).
    Иначе — допуск на опечатки через коэффициент схожести (Ratcliff/Obershelp,
    стандартный difflib, без внешних зависимостей): чем короче запрос, тем
    строже порог, чтобы короткие слова не собирали случайный мусор. Плюс
    partial-ratio для случая «опечатка + это начало/часть длинного названия».
    """
    if not n:
        return 0
    if n == q:
        return 100
    if n.startswith(q):
        return 94
    if q in n:
        return 88
    if n in q and len(n) >= max(3, len(q) * 0.6):
        # Название целиком содержится в запросе — годится для случая "полное
        # название + шум вокруг" (например, запрос "тайна дракона 2010 смотреть
        # онлайн" находит каталожное "Тайна дракона"). Но ТОЛЬКО если название
        # покрывает существенную часть запроса: иначе короткое однословное
        # название вроде "Тайна" будет засчитано как "подстрока запроса" для
        # ЛЮБОГО запроса, начинающегося с этого слова (в т.ч. "тайна дракна" —
        # опечатка в двухсловном запросе), и перебивать по баллам корректный
        # более длинный fuzzy-матч на "Тайна дракона". Короткие совпадения
        # такого рода обрабатываются ниже через обычный fuzzy-скор.
        return 78
    qlen = len(q)
    threshold = 0.82 if qlen <= 4 else 0.72 if qlen <= 8 else 0.62
    ratio = SequenceMatcher(None, q, n).ratio()
    if ratio < threshold and len(n) > qlen * 1.3:
        # длинное многословное название — пробуем сравнить запрос с лучшим
        # фрагментом внутри него, а не с названием целиком; порог чуть выше,
        # т.к. частичное совпадение легче словить случайно
        ratio = max(ratio, _partial_ratio(q, n) - 0.06)
    if ratio >= threshold:
        return int(ratio * 80)
    return 0


def _score_rows(q: str, rows) -> list[tuple[int, dict]]:
    scored = []
    for row in rows:
        rec = _row_to_record(row)
        best = max((_name_score(q, normalize_title(name))
                    for name in [rec['title'], rec['original_title'], *rec['alternative_titles']]),
                   default=0)
        if best:
            scored.append((best, rec))
    return scored


TRIGRAM_POSTING_CAP = 2000  # см. пояснение в catalog_search_sync


def _has_trigram_index(conn) -> bool:
    return conn.execute('SELECT 1 FROM title_trigrams LIMIT 1').fetchone() is not None


def _catalog_search_legacy(conn, q: str, limit: int) -> list[dict]:
    """Старый способ — полный скан по LIKE. Используется как страховка,
    пока триграммный индекс ещё не построен (см. rebuild_trigrams.py /
    admin-эндпоинт), и как safety-net, если триграммный путь неожиданно
    не дал ни одного кандидата с приемлемой релевантностью."""
    rows = conn.execute(
        '''SELECT * FROM title_catalog
           WHERE title_norm LIKE ? OR search_blob LIKE ?
           ORDER BY updated_at DESC LIMIT 300''',
        (f'%{q}%', f'%{q}%'),
    ).fetchall()
    scored = _score_rows(q, rows)
    scored.sort(key=lambda pair: (pair[0], bool(pair[1]['kinopoisk_id']), pair[1]['updated_at']), reverse=True)
    return [_catalog_item(rec) for _, rec in scored[:limit]]


def catalog_search_sync(query: str, limit: int = 30) -> list[dict]:
    """Поиск по каталогу, устойчивый к опечаткам и регистру, рассчитанный
    на каталог в сотни тысяч/миллионы записей.

    Схема: запрос режется на триграммы -> по индексу title_trigrams (trigram
    как ведущая колонка PK, поэтому это индексный доступ, а НЕ скан всей
    title_catalog) находим кандидатов с наибольшим пересечением триграмм ->
    на этом уже небольшом множестве (десятки-сотни записей, не миллионы)
    считаем точную релевантность в Python: точное совпадение/префикс/
    подстрока, а если ничего из этого нет — коэффициент схожести с
    адаптивным порогом (это и даёт устойчивость к опечаткам).
    """
    q = normalize_title(query)
    if not q:
        return []
    conn = _connect()
    try:
        if not _has_trigram_index(conn):
            return _catalog_search_legacy(conn, q, limit)

        if len(q) < 3:
            # Триграммы почти неинформативны на 1-2 символах — точный путь
            # (LIKE 'q%' по title_norm использует индекс idx_cat_title,
            # т.к. нет ведущего '%').
            rows = conn.execute(
                '''SELECT * FROM title_catalog
                   WHERE title_norm LIKE ? OR search_blob LIKE ?
                   ORDER BY updated_at DESC LIMIT 300''',
                (f'{q}%', f'%{q}%')).fetchall()
            candidate_rows = list(rows)
        else:
            trigrams = list(_trigrams(q))[:40]  # достаточно даже для длинных названий
            # "posting list capping": для каждой отдельной триграммы берём не
            # больше TRIGRAM_POSTING_CAP записей, прежде чем считать пересечения.
            # Без этого одна очень частая триграмма (например, из общеупотребимого
            # слова) на каталоге с сотнями тысяч записей может утянуть за собой
            # огромный список и сделать GROUP BY по всем найденным дорогим — с
            # ограничением стоимость запроса предсказуема независимо от размера
            # каталога и "перекошенности" словаря названий.
            # ORDER BY bucket, а не canonical_id: bucket — это crc32(canonical_id)
            # (см. _id_bucket), равномерно "перемешивающий" id. Если бы резали по
            # canonical_id напрямую, лимит систематически отсекал бы записи с
            # лексикографически бОльшим id — а id Кинопоиска коррелируют с датой
            # добавления фильма в их базу, так что урезались бы именно недавние
            # тайтлы. bucket убирает эту систематическую погрешность, а сортировка
            # всё равно бесплатна: данные и так лежат в этом порядке внутри ключа
            # (trigram, bucket, canonical_id) у WITHOUT ROWID таблицы.
            branch = ('SELECT canonical_id FROM title_trigrams WHERE trigram=? '
                      'ORDER BY bucket LIMIT ?')
            sub = ' UNION ALL '.join(f'SELECT * FROM ({branch})' for _ in trigrams)
            params = []
            for t in trigrams:
                params.extend((t, TRIGRAM_POSTING_CAP))
            cand = conn.execute(
                f'''SELECT canonical_id, COUNT(*) as hits FROM ({sub})
                    GROUP BY canonical_id ORDER BY hits DESC LIMIT 500''',
                params).fetchall()
            cand_ids = [r['canonical_id'] for r in cand]
            candidate_rows = []
            for i in range(0, len(cand_ids), 400):
                chunk = cand_ids[i:i + 400]
                ph = ','.join('?' * len(chunk))
                candidate_rows.extend(
                    conn.execute(f'SELECT * FROM title_catalog WHERE canonical_id IN ({ph})', chunk).fetchall())

        if not candidate_rows:
            # Ни у одной записи нет НИ ОДНОЙ общей триграммы с запросом:
            # подстроки q физически нет ни в title_norm, ни в search_blob
            # (любая подстрока несёт все свои триграммы), legacy-скан
            # гарантированно пуст — не делаем полный проход по таблице.
            return []
        scored = _score_rows(q, candidate_rows)
        if scored:
            scored.sort(key=lambda pair: (pair[0], bool(pair[1]['kinopoisk_id']), pair[1]['updated_at']), reverse=True)
            return [_catalog_item(rec) for _, rec in scored[:limit]]

        # Кандидатов с приемлемой релевантностью не нашлось.
        # Раньше здесь запускался ПОЛНЫЙ СКАН таблицы (legacy) — на каталоге
        # 1.4+ млн записей это 2-5 секунд на каждый «неудачный» запрос.
        # Триграммный путь уже покрыл ВСЕ записи, у которых есть хотя бы
        # одна общная триграмма с запросом — если среди них нет релевантных,
        # то legacy-скан гарантированно найдёт то же самое (пусто), но
        # потратит секунды. Единственное исключение — индекс ещё не построен,
        # но тогда мы и так в legacy-режиме (проверка выше).
        return []
    finally:
        conn.close()


def _catalog_item(rec: dict) -> dict:
    sources = {}
    if rec['kodik_id'] or rec['kodik_link']:
        sources['kodik'] = {'id': rec['kodik_id'] or '', 'link': rec['kodik_link'] or ''}
    if rec['anilibria_id'] or rec['anilibria_alias']:
        sources['anilibria'] = {'id': rec['anilibria_id'] or '', 'alias': rec['anilibria_alias'] or ''}
    if rec['kinopoisk_id']:
        sources['kinopoisk'] = {'id': rec['kinopoisk_id']}
    for key, value in (rec.get('sources') or {}).items():
        sources.setdefault(key, value)
    if rec['kinopoisk_id']:
        sources['kinobox'] = {'kinopoiskId': rec['kinopoisk_id']}
    else:
        sources.setdefault('kinobox', True)
    alts = rec['alternative_titles']
    return {
        'id': rec['canonical_id'],
        'kinopoiskId': rec['kinopoisk_id'] or '',
        'imdbId': rec['imdb_id'] or '',
        'tmdbId': rec['tmdb_id'] or '',
        'title': rec['title'],
        'original_title': rec['original_title'] or (alts[1] if len(alts) > 1 else ''),
        'alternative_titles': alts,
        'year': rec['year'] or '',
        'type': catalog_display_type(rec),
        'poster': rec['poster'] or '',
        'cover': rec['cover'] or '',
        'description': rec['description'] or '',
        'shortDescription': rec['short_description'] or '',
        'genres': rec['genres'],
        'countries': rec['countries'],
        'rating_kp': rec['rating_kp'],
        'rating_imdb': rec['rating_imdb'],
        'rating_tmdb': rec['rating_tmdb'],
        'vote_count_tmdb': rec['vote_count_tmdb'] or 0,
        'sources': sources,
        'source': 'catalog',
        'kinopoiskIdTrusted': bool(rec['kinopoisk_id']),
    }


def catalog_filter_new(items: list[dict]) -> list[dict]:
    """Оставляет только тайтлы, которых ещё нет в каталоге (для build_catalog.py)."""
    ids = [str((it or {}).get('kinopoiskId') or '') for it in items or []]
    ids = [x for x in ids if x]
    if not ids:
        return list(items or [])
    conn = _connect()
    try:
        placeholders = ','.join('?' * len(ids))
        existing = {r[0] for r in conn.execute(
            f'SELECT kinopoisk_id FROM title_catalog WHERE kinopoisk_id IN ({placeholders})', ids).fetchall()}
    finally:
        conn.close()
    return [it for it in items if not it.get('kinopoiskId') or str(it['kinopoiskId']) not in existing]

def catalog_existing_kp_ids(ids: list) -> set:
    """Какие из перечисленных kp-id уже есть в каталоге. Нужно сборщику,
    чтобы не тратить квоту API на карточки, которые и так отбрасываются
    при сохранении (catalog_filter_new)."""
    ids = [str(x) for x in ids or [] if x]
    out = set()
    if not ids:
        return out
    conn = _connect()
    try:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            ph = ','.join('?' * len(chunk))
            out |= {r[0] for r in conn.execute(
                f'SELECT kinopoisk_id FROM title_catalog WHERE kinopoisk_id IN ({ph})',
                chunk).fetchall()}
    finally:
        conn.close()
    return out

def catalog_get_by_kp(kp_id: str) -> dict | None:
    if not kp_id:
        return None
    conn = _connect()
    try:
        row = conn.execute('SELECT * FROM title_catalog WHERE kinopoisk_id=? LIMIT 1', (str(kp_id),)).fetchone()
    finally:
        conn.close()
    return _catalog_item(_row_to_record(row)) if row else None

def catalog_get_by_field(field: str, value: str) -> dict | None:
    if field not in ('kinopoisk_id', 'imdb_id', 'tmdb_id', 'kodik_id',
                     'anilibria_id', 'canonical_id'):
        return None
    conn = _connect()
    try:
        row = conn.execute(
            f'SELECT * FROM title_catalog WHERE {field}=? LIMIT 1', (str(value),)).fetchone()
    finally:
        conn.close()
    return _catalog_item(_row_to_record(row)) if row else None


def catalog_get_by_title_norm(norm: str) -> dict | None:
    if not norm:
        return None
    conn = _connect()
    try:
        row = conn.execute(
            'SELECT * FROM title_catalog WHERE title_norm=? ORDER BY updated_at DESC LIMIT 1',
            (norm,)).fetchone()
    finally:
        conn.close()
    return _catalog_item(_row_to_record(row)) if row else None

def catalog_cleanup_sync() -> dict:
    """Чистка известных неверных склеек без пересборки БД:
    1) AniLiberty раздаёт ТОЛЬКО аниме — снимаем его источники у не-аниме записей;
    2) ссылка Kodik /serial/ или /season/ не может быть у фильма — снимаем её.
    После чистки удали испорченную запись через «🗑» и повтори поиск на сайте —
    она пересоздастся уже по строгим правилам склейки."""
    conn = _connect()
    stats = {'checked': 0, 'anilibria_fixed': 0, 'kodik_fixed': 0}
    try:
        rows = conn.execute('SELECT * FROM title_catalog').fetchall()
        update_fields = [f for f in _FIELDS if f != 'canonical_id']
        for row in rows:
            stats['checked'] += 1
            rec = _row_to_record(row)
            changed = False
            ctype = coarse_type(rec)

            if ctype not in ('anime', 'other') and (rec['anilibria_id'] or rec['anilibria_alias']):
                rec['anilibria_id'] = ''; rec['anilibria_alias'] = ''
                srcs = dict(rec.get('sources') or {}); srcs.pop('anilibria', None)
                rec['sources'] = srcs
                changed = True; stats['anilibria_fixed'] += 1

            link = str(rec.get('kodik_link') or '').lower()
            if ctype == 'movie' and ('/serial/' in link or '/season/' in link):
                rec['kodik_id'] = ''; rec['kodik_link'] = ''
                srcs = dict(rec.get('sources') or {}); srcs.pop('kodik', None)
                rec['sources'] = srcs
                changed = True; stats['kodik_fixed'] += 1

            if changed:
                conn.execute(
                    f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                    _encode_record(rec)[1:] + (row['canonical_id'],))
        conn.commit()
        stats['fixed'] = stats['anilibria_fixed'] + stats['kodik_fixed']
        return stats
    finally:
        conn.close()


def catalog_delete_sync(query: str | None = None, ids: list[str] | None = None,
                        dry_run: bool = False) -> dict:
    """Удаление записей по подстроке названия или по списку canonical_id.
    dry_run=True — ничего не удалять, а вернуть превью: сколько записей
    попадает под запрос + первые из них. Админка сначала показывает список
    и только после подтверждения выполняет реальное удаление."""
    conn = _connect()
    try:
        if ids:
            target_ids = [str(i) for i in ids]
        elif query:
            qn = normalize_title(query)
            if not qn:
                return {'deleted': 0}
            rows = conn.execute('SELECT canonical_id FROM title_catalog WHERE title_norm LIKE ? OR search_blob LIKE ?',
                                (f'%{qn}%', f'%{qn}%')).fetchall()
            target_ids = [r['canonical_id'] for r in rows]
        else:
            return {'deleted': 0}
        if not target_ids:
            return {'deleted': 0}
        if dry_run:
            preview_ids = target_ids[:30]
            placeholders = ','.join('?' * len(preview_ids))
            prows = conn.execute(
                f'SELECT * FROM title_catalog WHERE canonical_id IN ({placeholders})',
                preview_ids).fetchall()
            preview = [{'id': r['canonical_id'], 'title': r['title'],
                        'year': r['year'] or '', 'type': r['type'] or ''} for r in prows]
            return {'count': len(target_ids), 'preview': preview}
        # SQLite не любит больше ~999 параметров: при удалении по подстроке
        # target_ids может быть тысячи — чанкуем по 500.
        deleted = 0
        for i in range(0, len(target_ids), 500):
            chunk = target_ids[i:i + 500]
            placeholders = ','.join('?' * len(chunk))
            cur = conn.execute(f'DELETE FROM title_catalog WHERE canonical_id IN ({placeholders})', chunk)
            deleted += max(0, cur.rowcount)
            conn.execute(f'DELETE FROM title_trigrams WHERE canonical_id IN ({placeholders})', chunk)
        conn.commit()
        return {'deleted': deleted}
    finally:
        conn.close()

def catalog_count() -> int:
    conn = _connect()
    try:
        return conn.execute('SELECT COUNT(*) FROM title_catalog').fetchone()[0]
    finally:
        conn.close()

# ==================== Админский менеджер каталога ====================

# SQL-условия категорий: по типу И ЖАНРАМ (аниме/мульты у КП — жанры, тип у
# таких записей — «Фильм»/«Сериал»). LIKE в SQLite нечувствителен к регистру
# только для ASCII — для кириллицы дублируем заглавную/строчную формы.
# genres — JSON-массив строк, поэтому обычный LIKE по подстроке.
_ANIME_SQL = ("(type LIKE '%аним%' OR type LIKE '%Аним%' OR type LIKE '%anime%' "
              "OR genres LIKE '%аниме%' OR genres LIKE '%Аниме%')")
_CARTOON_SQL = ("(type LIKE '%мульт%' OR type LIKE '%Мульт%' OR type LIKE '%cartoon%' OR type LIKE '%animated%' "
                "OR genres LIKE '%мульт%' OR genres LIKE '%Мульт%')")
_TYPE_SQL = {
    'anime': _ANIME_SQL,
    # мультики НЕ исключают аниме: тайтл с жанрами «аниме»+«мультфильм»
    # (у КП так помечено большинство аниме) показывается в ОБЕИХ категориях
    'cartoon': _CARTOON_SQL,
    'series': (f"(type LIKE '%ериал%' OR type LIKE '%serial%' OR type LIKE '%series%') "
               f"AND NOT {_ANIME_SQL} AND NOT {_CARTOON_SQL}"),
    'movie': (f"(type LIKE '%ильм%' OR type LIKE '%movie%' OR type LIKE '%film%') "
              f"AND NOT {_ANIME_SQL} AND NOT {_CARTOON_SQL}"),
}


_SORT_SQL = {
    # «Популярные» (дефолт): голоса TMDB (показатель известности, как у
    # больших сайтов), затем рейтинг КП. Заглушки без голосов (kodik-минимал,
    # старые записи) уходят в конец. canonical_id в хвосте — стабильная пагинация.
    'pop': "COALESCE(vote_count_tmdb, 0) DESC, COALESCE(rating_kp, 0) DESC, canonical_id",
    'rating': "COALESCE(rating_kp, 0) DESC, COALESCE(rating_imdb, 0) DESC, COALESCE(rating_tmdb, 0) DESC, canonical_id",
        # «Свежие» = по ГОДУ ВЫХОДА (новее выше). Раньше был updated_at — момент,
    # когда запись трогали в БД (сборщик/мержи), из-за этого порядок выглядел
    # хаотично: 2026, 2008, 2026. Записи без года (CAST '' = 0) — в конец.
    'fresh': "CAST(year AS INTEGER) DESC, COALESCE(vote_count_tmdb, 0) DESC, canonical_id",
}


def catalog_admin_list_sync(query: str = '', type_filter: str = '', year_from: int = 0,
                            year_to: int = 0, missing_kp: bool = False,
                            page: int = 1, page_size: int = 50,
                            min_rating: float = 0.0, rich_only: bool = False,
                            genre: str = '', sort: str = 'pop',
                            missing_poster: bool = False, missing_desc: bool = False) -> dict:
    """Выдача каталога с фильтрами, жанром, сортировкой и пагинацией:
    менеджер админки и публичная страница «Каталог».

    Жанр — элемент JSON-массива genres. LIKE в SQLite регистрозависим для
    кириллицы, а источники пишут жанры в разных регистрах (TMDB «Боевик»,
    API Кинопоиска «боевик») — матчатся оба варианта.

    Двухфазная выборка: сначала ТОЛЬКО canonical_id с ORDER BY + LIMIT
    (сортировщик SQLite при этом держит в памяти верхние N тонких строк;
    сортировка полных карточек с описаниями на 1.4 млн записей ела бы
    секунды и сотни МБ), затем полные записи по IN(...)."""
    where, params = [], []
    q = normalize_title(query or '')
    if q:
        where.append('(title_norm LIKE ? OR search_blob LIKE ?)')
        params.extend((f'%{q}%', f'%{q}%'))
    cond = _TYPE_SQL.get(str(type_filter or ''))
    if cond:
        where.append(cond)
    if year_from or year_to:
        lo, hi = int(year_from or 1900), int(year_to or 2100)
        where.append('CAST(year AS INTEGER) BETWEEN ? AND ?')
        params.extend((lo, hi))
    if missing_kp:
        where.append("(kinopoisk_id IS NULL OR kinopoisk_id = '')")
    if missing_poster:
        where.append("(poster IS NULL OR poster = '')")
    if missing_desc:
        where.append("(description IS NULL OR description = '')")
    if min_rating:
        where.append('(rating_kp >= ? OR rating_imdb >= ? OR rating_tmdb >= ?)')
        params.extend([float(min_rating)] * 3)
    if rich_only:
        where.append("poster != ''")
    if genre:
        # несколько жанров через запятую, семантика «И»: запись должна
        # содержать ВСЕ выбранные жанры (каждый — отдельное LIKE-условие)
        for part in str(genre).split(','):
            g = part.strip()[:40].replace('"', '').replace('%', '').replace('_', '')
            if not g:
                continue
            where.append('(genres LIKE ? OR genres LIKE ?)')
            params.extend((f'%"{g}"%', f'%"{g.lower()}"%'))
    w = ('WHERE ' + ' AND '.join(where)) if where else ''
    order = _SORT_SQL.get(str(sort or 'pop').strip(), _SORT_SQL['pop'])
    conn = _connect()
    try:
        capped = conn.execute(
            f'SELECT COUNT(*) FROM (SELECT 1 FROM title_catalog {w} LIMIT 10001)',
            params).fetchone()[0]
        offset = (max(1, int(page)) - 1) * int(page_size)
        id_rows = conn.execute(
            f'SELECT canonical_id FROM title_catalog {w} ORDER BY {order} LIMIT ? OFFSET ?',
            params + [int(page_size), offset]).fetchall()
        items = []
        if id_rows:
            ids = [r[0] for r in id_rows]
            ph = ','.join('?' * len(ids))
            rows = conn.execute(f'SELECT * FROM title_catalog WHERE canonical_id IN ({ph})', ids).fetchall()
            by_id = {r['canonical_id']: r for r in rows}
            items = [_catalog_item(_row_to_record(by_id[i])) for i in ids if i in by_id]
        return {'total': capped, 'total_capped': capped > 10000,
                'page': max(1, int(page)), 'page_size': int(page_size), 'items': items}
    finally:
        conn.close()


_ADMIN_EDITABLE = ('title', 'original_title', 'year', 'type', 'poster', 'cover',
                   'description', 'short_description', 'kinopoisk_id', 'imdb_id',
                   'tmdb_id', 'kodik_id', 'kodik_link', 'anilibria_id', 'anilibria_alias',
                   'genres')


def catalog_admin_update_sync(canonical_id: str, fields: dict) -> dict | None:
    """Ручное редактирование записи из админки. Меняются ТОЛЬКО поля из
    белого списка; title_norm/search_blob и триграммы пересчитываются.
    canonical_id НЕ меняется — на него уже могут ссылаться ссылки, история
    и библиотеки пользователей. Пустое значение поля = очистить поле."""
    # жанры: строка "Боевик, Драма" → список
    # ВАЖНО: НЕ json.dumps! _encode_record сам кодирует JSON-поля.
    # Прошлая версия делала двойное кодирование — жанры превращались в строку.
    if 'genres' in fields:
        raw = fields['genres']
        if isinstance(raw, str):
            gl = [g.strip() for g in raw.split(',') if g.strip()]
        elif isinstance(raw, list):
            gl = [str(g).strip() for g in raw if str(g).strip()]
        else:
            gl = []
        fields['genres'] = gl
    with _WRITE_LOCK:
        conn = _connect()
        try:
            row = conn.execute('SELECT * FROM title_catalog WHERE canonical_id=?',
                               (canonical_id,)).fetchone()
            if row is None:
                return None
            rec = _row_to_record(row)
            rec.update(fields)
            if not str(rec.get('title') or '').strip():
                return None  # пустое название недопустимо
            # производные поля пересчитываем из нового title
            rec['title_norm'] = normalize_title(rec['title'])
            alts = list(rec.get('alternative_titles') or [])
            if rec['title'] not in alts:
                alts.insert(0, rec['title'])
            rec['alternative_titles'] = alts[:100]
            rec['search_blob'] = normalize_title(' '.join(alts))
            rec['updated_at'] = time.time()
            # синхронизируем sources-словарь с изменёнными id-полями,
            # чтобы _catalog_item не «воскрешал» удалённый источник
            srcs = dict(rec.get('sources') or {})
            if 'kinopoisk_id' in fields:
                if rec['kinopoisk_id']:
                    srcs['kinopoisk'] = {'id': rec['kinopoisk_id']}
                else:
                    srcs.pop('kinopoisk', None)
                    srcs.pop('kinobox', None)
            if 'kodik_id' in fields or 'kodik_link' in fields:
                if rec['kodik_id'] or rec['kodik_link']:
                    srcs['kodik'] = {'id': rec['kodik_id'] or '', 'link': rec['kodik_link'] or ''}
                else:
                    srcs.pop('kodik', None)
            if 'anilibria_id' in fields or 'anilibria_alias' in fields:
                if rec['anilibria_id'] or rec['anilibria_alias']:
                    srcs['anilibria'] = {'id': rec['anilibria_id'] or '', 'alias': rec['anilibria_alias'] or ''}
                else:
                    srcs.pop('anilibria', None)
            rec['sources'] = srcs

            update_fields = [f for f in _FIELDS if f != 'canonical_id']
            conn.execute(
                f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                _encode_record(rec)[1:] + (canonical_id,))
            _write_trigrams(conn, canonical_id, rec)
            conn.commit()
            return _catalog_item(rec)
        finally:
            conn.close()

def catalog_dashboard_stats_sync() -> dict:
    """Статистика каталога для дашборда: одним сканом — счётчики по
    категориям (те же условия _TYPE_SQL: по типу И жанрам), «без id/
    постера/описания» и обновления за сегодня. Кэшируется в main.py на 60с,
    поэтому полный скан приемлем. Аниме и мультики перекрываются по запросу
    (тайтл с обоими жанрами считается в обеих категориях) — «Другое» из-за
    этого может быть чуть занижено, отрицательность отсечена."""
    lt = time.localtime()
    today_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    sql = f'''SELECT COUNT(*),
        SUM(CASE WHEN (kinopoisk_id IS NULL OR kinopoisk_id='') THEN 1 ELSE 0 END),
        SUM(CASE WHEN (poster IS NULL OR poster='') THEN 1 ELSE 0 END),
        SUM(CASE WHEN (description IS NULL OR description='') THEN 1 ELSE 0 END),
        SUM(CASE WHEN updated_at >= ? THEN 1 ELSE 0 END),
        SUM(CASE WHEN {_TYPE_SQL['anime']} THEN 1 ELSE 0 END),
        SUM(CASE WHEN {_TYPE_SQL['cartoon']} THEN 1 ELSE 0 END),
        SUM(CASE WHEN {_TYPE_SQL['series']} THEN 1 ELSE 0 END),
        SUM(CASE WHEN {_TYPE_SQL['movie']} THEN 1 ELSE 0 END)
        FROM title_catalog'''
    conn = _connect()
    try:
        row = conn.execute(sql, (today_start,)).fetchone()
    finally:
        conn.close()
    total = int(row[0] or 0)
    anime, cartoon, series, movie = (int(row[i] or 0) for i in (5, 6, 7, 8))
    return {
        'total': total, 'movie': movie, 'series': series, 'anime': anime,
        'cartoon': cartoon, 'other': max(0, total - anime - cartoon - series - movie),
        'missing_kp': int(row[1] or 0), 'missing_poster': int(row[2] or 0),
        'missing_desc': int(row[3] or 0), 'updated_today': int(row[4] or 0),
    }

# ==================== Дозаполнение отсутствующих kinopoiskId ====================
# У части записей нет ни одного внешнего id (kinopoiskId/imdbId/tmdbId/...) —
# они хранятся под "синтетическим" canonical_id вида title:название:год.
# Такой тайтл виден в каталоге, но плеер не может его открыть напрямую: сайт
# пытается на лету подобрать kinopoiskId через /api/kinopoisk/resolve при
# каждом открытии, и если это не получилось — тайтл выглядит "нерабочим".
# Это фоновая admin-задача, которая точечно находит и проставляет им реальный
# id через builder-пул ключей (не трогая лимиты сайта).

def catalog_count_missing_kp_ids() -> int:
    conn = _connect()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM title_catalog WHERE kinopoisk_id IS NULL OR kinopoisk_id=''").fetchone()[0]
    finally:
        conn.close()


def catalog_get_missing_kp_ids_sync(limit: int = 50, after_id: str = '') -> list[dict]:
    """Постранично отдаёт записи без kinopoiskId, упорядоченные по
    canonical_id — так можно спокойно продолжить с места остановки между
    запусками, просто запомнив canonical_id последней обработанной записи."""
    conn = _connect()
    try:
        rows = conn.execute(
            '''SELECT * FROM title_catalog
               WHERE (kinopoisk_id IS NULL OR kinopoisk_id='') AND canonical_id > ?
               ORDER BY canonical_id LIMIT ?''',
            (after_id, limit)).fetchall()
        return [_row_to_record(r) for r in rows]
    finally:
        conn.close()


def catalog_backfill_kp_id_sync(old_canonical_id: str, resolved_item: dict) -> str:
    """Пристраивает найденный kinopoiskId к КОНКРЕТНОЙ уже существующей
    записи-заглушке (по её текущему canonical_id — мы уже знаем, какую именно
    запись дозаполняем, поэтому не используем общую _find_existing с её
    эвристикой по году/типу, а действуем напрямую и однозначно):

    - если такой kinopoiskId уже принадлежит ДРУГОЙ (более полной) записи —
      сливаем заглушку в неё и удаляем дубликат-заглушку (не плодим копии);
    - иначе просто дополняем саму заглушку данными из Кинопоиска, НЕ меняя
      её canonical_id (на него уже могли ссылаться, например, в истории).

    Возвращает: 'updated' | 'merged_into_existing' | 'no_match'.
    """
    rec = _item_to_record(resolved_item)
    if not rec or not rec.get('kinopoisk_id'):
        return 'no_match'
    with _WRITE_LOCK:
        conn = _connect()
        try:
            stub_row = conn.execute('SELECT * FROM title_catalog WHERE canonical_id=?',
                                    (old_canonical_id,)).fetchone()
            if stub_row is None:
                return 'no_match'  # уже обработали/удалили в предыдущем прогоне
            stub = _row_to_record(stub_row)
            update_fields = [f for f in _FIELDS if f != 'canonical_id']

            other_row = conn.execute('SELECT * FROM title_catalog WHERE kinopoisk_id=? AND canonical_id != ?',
                                     (rec['kinopoisk_id'], old_canonical_id)).fetchone()
            if other_row is not None:
                other = _row_to_record(other_row)
                merged = _merge_records(other, stub)
                conn.execute(
                    f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                    _encode_record(merged)[1:] + (other['canonical_id'],))
                _write_trigrams(conn, other['canonical_id'], merged)
                conn.execute('DELETE FROM title_catalog WHERE canonical_id=?', (old_canonical_id,))
                conn.execute('DELETE FROM title_trigrams WHERE canonical_id=?', (old_canonical_id,))
                conn.commit()
                return 'merged_into_existing'

            merged = _merge_records(stub, rec)
            conn.execute(
                f'UPDATE title_catalog SET {",".join(f"{f}=?" for f in update_fields)} WHERE canonical_id=?',
                _encode_record(merged)[1:] + (old_canonical_id,))
            _write_trigrams(conn, old_canonical_id, merged)
            conn.commit()
            return 'updated'
        finally:
            conn.close()


async def catalog_backfill_kp_id(old_canonical_id: str, resolved_item: dict) -> str:
    return await asyncio.to_thread(catalog_backfill_kp_id_sync, old_canonical_id, resolved_item)


# ==================== Перестройка триграммного индекса ====================
# Разовая операция после деплоя поиска с опечатками на уже существующую БД.
# Прогресс пишем в module-level dict, а не куда-то в БД — его читает админка
# через поллинг (см. /api/admin/overview), запись из фонового потока в простой
# dict под GIL безопасна для наших целей (никаких инвариантов между полями
# не требуется, только моментальный снимок для отображения).
_TRIGRAM_REBUILD_STATE = {
    'running': False, 'done': 0, 'total': 0,
    'started_at': 0.0, 'finished_at': 0.0, 'error': None,
}


def trigram_rebuild_status() -> dict:
    return dict(_TRIGRAM_REBUILD_STATE)


_TG_COUNT_CACHE = {'ts': 0.0, 'indexed': 0}

def trigram_index_stats() -> dict:
    """Сколько записей проиндексировано под fuzzy-поиск. COUNT(DISTINCT)
    по триграммам на миллионном каталоге — тяжёлый запрос, а /api/admin/overview
    опрашивается каждые 2.5с из админки: само число кэшируем на 15с
    (статус перестройки отдаётся всегда без кэша — прогресс виден сразу)."""
    now = time.time()
    if now - _TG_COUNT_CACHE['ts'] > 15:
        conn = _connect()
        try:
            _TG_COUNT_CACHE['indexed'] = conn.execute(
                'SELECT COUNT(DISTINCT canonical_id) FROM title_trigrams').fetchone()[0]
            _TG_COUNT_CACHE['ts'] = now
        finally:
            conn.close()
    return {'indexed_titles': _TG_COUNT_CACHE['indexed'], 'rebuild': trigram_rebuild_status()}


def catalog_rebuild_trigrams_sync(batch_size: int = 3000, progress: bool = True) -> dict:
    """Разовая (пере)постройка триграммного индекса для ВСЕХ записей каталога.

    Нужно запустить один раз после обновления кода на уже существующей БД
    (например, с 1 430 740 тайтлами) — до этого поиск автоматически работает
    по старой схеме (LIKE-скан), см. _has_trigram_index/_catalog_search_legacy,
    так что сайт не сломается, если забыть это сделать, но опечатки не будут
    учитываться, пока индекс не построен.

    Использовать так: `python3 -c "from catalog_store import catalog_rebuild_trigrams_sync as r; r()"`,
    отдельный скрипт rebuild_trigrams.py, либо кнопка в админке (запускает
    это в фоне через catalog_rebuild_trigrams, см. main.py).
    """
    if _TRIGRAM_REBUILD_STATE['running']:
        return {'indexed': 0, 'total': 0, 'skipped': 'already_running'}
    conn = _connect()
    try:
        total = conn.execute('SELECT COUNT(*) FROM title_catalog').fetchone()[0]
        _TRIGRAM_REBUILD_STATE.update(running=True, done=0, total=total,
                                       started_at=time.time(), finished_at=0.0, error=None)
        conn.execute('DELETE FROM title_trigrams')
        conn.commit()
        done = 0
        last_id = ''
        while True:
            rows = conn.execute(
                'SELECT * FROM title_catalog WHERE canonical_id > ? ORDER BY canonical_id LIMIT ?',
                (last_id, batch_size)).fetchall()
            if not rows:
                break
            for row in rows:
                rec = _row_to_record(row)
                _write_trigrams(conn, rec['canonical_id'], rec)
                last_id = rec['canonical_id']
            conn.commit()
            done += len(rows)
            _TRIGRAM_REBUILD_STATE['done'] = done
            if progress:
                print(f'[catalog] триграммы: {done}/{total}')
        return {'indexed': done, 'total': total}
    except Exception as e:
        _TRIGRAM_REBUILD_STATE['error'] = str(e)
        raise
    finally:
        _TRIGRAM_REBUILD_STATE['running'] = False
        _TRIGRAM_REBUILD_STATE['finished_at'] = time.time()
        conn.close()


async def catalog_upsert(items: list[dict]):
    await asyncio.to_thread(catalog_upsert_sync, items)


async def catalog_rebuild_trigrams(batch_size: int = 3000) -> dict:
    return await asyncio.to_thread(catalog_rebuild_trigrams_sync, batch_size, True)


async def catalog_search(query: str, limit: int = 30) -> list[dict]:
    return await asyncio.to_thread(catalog_search_sync, query, limit)


def catalog_get_by_items_sync(items: list[dict]) -> list[dict]:
    """Достаёт из каталога канонические записи, соответствующие уже
    полученным «сырым» результатам источников (Kodik/Anilibria/Кинопоиск) —
    по внешним id/названию самой записи, а не по тексту исходного поискового
    запроса пользователя.

    Нужна для случая, когда пользователь ищет с опечаткой: Кинопоиск умеет
    находить тайтл несмотря на опечатку, и мы сохраняем его в БД под верным
    названием, но повторный поиск в БД той же (ошибочной) строкой запроса
    ничего не найдёт, т.к. catalog_search делает строгий LIKE-поиск по
    подстроке. Здесь же мы ищем ровно те записи, которые только что были
    получены/сохранены — используя ту же логику сопоставления, что и при
    записи (_find_existing), поэтому опечатка в исходном запросе не мешает.
    """
    conn = _connect()
    try:
        seen = set()
        result = []
        for item in items or []:
            rec = _item_to_record(item)
            if not rec:
                continue
            row = _find_existing(conn, rec)
            if row is None:
                continue
            out = _catalog_item(_row_to_record(row))
            if out['id'] in seen:
                continue
            seen.add(out['id'])
            result.append(out)
        return result
    finally:
        conn.close()


async def catalog_get_by_items(items: list[dict]) -> list[dict]:
    return await asyncio.to_thread(catalog_get_by_items_sync, items)

def catalog_random_sync(limit: int = 1, exclude_id: str | None = None,
                        require_rich: bool = True) -> list[dict]:
    """Случайные тайтлы из локального каталога (без внешних запросов).
    require_rich=True — только записи с постером и описанием, чтобы карточка выглядела прилично."""
    conn = _connect()
    try:
        base_where = ['canonical_id IS NOT NULL']
        base_params: list = []
        if exclude_id:
            base_where.append('canonical_id != ?')
            base_params.append(str(exclude_id))
        rich_where = base_where + ["poster != ''", "description != ''"]
        rows = conn.execute(
            f'SELECT * FROM title_catalog WHERE {" AND ".join(rich_where)} '
            f'ORDER BY RANDOM() LIMIT ?', (*base_params, max(1, int(limit)))).fetchall()
        if not rows and require_rich:
            rows = conn.execute(
                f'SELECT * FROM title_catalog WHERE {" AND ".join(base_where)} '
                f'ORDER BY RANDOM() LIMIT ?', (*base_params, max(1, int(limit)))).fetchall()
    finally:
        conn.close()
    return [_catalog_item(_row_to_record(r)) for r in rows]

RANDOM_CATEGORIES = ('movie', 'series', 'anime', 'cartoon')


def catalog_random_filtered_sync(types: list[str], exclude_id: str | None = None,
                                 year_from: int = 0, year_to: int = 0,
                                 min_rating: float = 0.0) -> list[dict]:
    """Случайный тайтл из каталога с фильтром по категориям, годам и рейтингу.

    ВСЕ фильтры (категории — через те же регистронезависимые SQL-паттерны,
    что в менеджере каталога; постер+описание; годы; рейтинг) применяются
    в SQL, а выбор делает SQLite через ORDER BY RANDOM() LIMIT — как в
    catalog_random_sync. Старая версия вытаскивала ВСЮ таблицу с описаниями
    в Python на каждый клик «Случайное» — на миллионном каталоге это
    секунды и сотни МБ памяти."""
    wanted = {t for t in (types or []) if t in RANDOM_CATEGORIES}
    exclude = str(exclude_id) if exclude_id else ''
    conn = _connect()
    try:
        base_where, params = [], []
        if wanted:
            base_where.append('(' + ' OR '.join(_TYPE_SQL[t] for t in sorted(wanted)) + ')')
        if year_from:
            base_where.append('CAST(year AS INTEGER) >= ?')
            params.append(int(year_from))
        if year_to:
            base_where.append('CAST(year AS INTEGER) <= ?')
            params.append(int(year_to))
        if min_rating:
            base_where.append('(rating_kp >= ? OR rating_imdb >= ? OR rating_tmdb >= ?)')
            params.extend([float(min_rating)] * 3)
        # сначала «богатые» записи (постер + описание), при неудаче — любые
        for rich_sql in ("poster != '' AND description != ''", ''):
            where = list(base_where)
            if rich_sql:
                where.append(rich_sql)
            w = ('WHERE ' + ' AND '.join(where)) if where else ''
            rows = conn.execute(
                f'SELECT * FROM title_catalog {w} ORDER BY RANDOM() LIMIT 5',
                params).fetchall()
            rows = [r for r in rows if r['canonical_id'] != exclude]
            if rows:
                return [_catalog_item(_row_to_record(rows[0]))]
        return []
    finally:
        conn.close()


async def catalog_random_filtered(types: list[str], exclude_id: str | None = None,
                                  year_from: int = 0, year_to: int = 0,
                                  min_rating: float = 0.0) -> list[dict]:
    return await asyncio.to_thread(catalog_random_filtered_sync, types, exclude_id,
                                   int(year_from), int(year_to), float(min_rating))

async def catalog_random(limit: int = 1, exclude_id: str | None = None) -> list[dict]:
    return await asyncio.to_thread(catalog_random_sync, limit, exclude_id)

init_catalog_db()