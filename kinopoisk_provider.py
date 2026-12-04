import os
import re
import time
import json
import hashlib
import sqlite3
import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DB_PATH = os.getenv("DB_PATH", "cache.db")
KEYS_FILE = os.getenv("API_KEYS_FILE", "api_keys.json")

API1_BASE = os.getenv(
    "KINOPOISK_API1_BASE",
    "https://kinopoiskapiunofficial.tech",
).rstrip("/")

API2_BASE = os.getenv(
    "KINOPOISK_API2_BASE",
    "https://api.poiskkino.dev",
).rstrip("/")

PROXY = os.getenv("KINOPOISK_PROXY_URL") or None

# Сколько попыток сделать при временной ошибке сети.
REQUEST_RETRIES = max(0, int(os.getenv("KINOPOISK_REQUEST_RETRIES", "2")))

# Небольшая задержка перед повторной попыткой.
RETRY_DELAY = max(0.0, float(os.getenv("KINOPOISK_RETRY_DELAY", "0.5")))

_DEFAULT_KEYS = {
    "admin": {
        "password": "",
        "secret": "insecure-change-me",
    },
    "kinopoisk_unofficial": {
        "site_keys": [],
        "builder_keys": [],
    },
    "poiskkino": {
        "site_keys": [],
        "builder_keys": [],
    },
    "tmdb": "",
    "limits": {
        "api1_daily": 500,
        "api2_daily": 200,
    },
}


def load_keys() -> dict:
    """Загрузить api_keys.json + поддержать старые ENV-переменные."""
    data = {}

    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f) or {}
    except FileNotFoundError:
        logger.warning(
            "[keys] %s не найден — создай его по шаблону, ключей не будет!",
            KEYS_FILE,
        )
    except Exception as exc:
        logger.warning("[keys] %s битый: %s", KEYS_FILE, exc)

    merged = json.loads(json.dumps(_DEFAULT_KEYS))

    if isinstance(data, dict):
        for section, value in data.items():
            if (
                isinstance(value, dict)
                and isinstance(merged.get(section), dict)
            ):
                merged[section].update(value)
            else:
                merged[section] = value

    # Старый формат ENV для API1.
    env1 = [
        x.strip()
        for x in os.getenv("KINOPOISK_API_KEYS", "").split(",")
        if x.strip()
    ]

    if env1 and not merged["kinopoisk_unofficial"]["site_keys"]:
        merged["kinopoisk_unofficial"]["site_keys"] = env1

    legacy = os.getenv("KINOPOISK_API_KEY", "").strip()

    if legacy and not merged["kinopoisk_unofficial"]["site_keys"]:
        merged["kinopoisk_unofficial"]["site_keys"] = [legacy]

    # Старый ENV для API2.
    env2 = os.getenv("KINOPOISK_API_KEY_2", "").strip()

    if env2 and not merged["poiskkino"]["site_keys"]:
        merged["poiskkino"]["site_keys"] = [env2]

    envt = os.getenv("TMDB_API_KEY", "").strip()

    if envt and not merged.get("tmdb"):
        merged["tmdb"] = envt

    return merged


KEYS = load_keys()

ADMIN_PASSWORD = str(
    (KEYS.get("admin") or {}).get("password") or ""
)

ADMIN_SECRET = str(
    (KEYS.get("admin") or {}).get("secret")
    or "insecure-change-me"
)

TMDB_KEY = str(KEYS.get("tmdb") or "")

LIMITS = KEYS.get("limits") or {}

API1_LIMIT = int(LIMITS.get("api1_daily", 500))
API2_LIMIT = int(LIMITS.get("api2_daily", 200))


def api_keys(api_name: str, pool: str) -> list[str]:
    """
    Вернуть ключи конкретного API и конкретного пула.

    api1 -> kinopoisk_unofficial
    api2 -> poiskkino

    pool:
      site
      builder
    """
    section = (
        "kinopoisk_unofficial"
        if api_name == "api1"
        else "poiskkino"
    )

    raw = (
        (KEYS.get(section) or {}).get(f"{pool}_keys")
        or []
    )

    return [
        str(k).strip()
        for k in raw
        if str(k).strip()
    ]


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

HTTP_CLIENT: httpx.AsyncClient | None = None
HTTP_CLIENT_LOCK = asyncio.Lock()


async def _get_http_client() -> httpx.AsyncClient:
    global HTTP_CLIENT

    if HTTP_CLIENT is None:
        async with HTTP_CLIENT_LOCK:
            if HTTP_CLIENT is None:
                HTTP_CLIENT = httpx.AsyncClient(
                    timeout=12.0,
                    proxy=PROXY,
                    follow_redirects=True,
                )

    return HTTP_CLIENT


async def close_http_client():
    """Закрыть общий HTTP-клиент при остановке приложения."""
    global HTTP_CLIENT

    if HTTP_CLIENT is not None:
        await HTTP_CLIENT.aclose()
        HTTP_CLIENT = None


# ---------------------------------------------------------------------------
# SQLite usage accounting
# ---------------------------------------------------------------------------

def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)

    conn.execute("PRAGMA busy_timeout=10000")

    return conn


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())

def _key_usage(key: str) -> str:
    """Имя счётчика расхода, привязанное к ЗНАЧЕНИЮ ключа, а не к позиции
    в пуле. Один и тот же ключ (продублированный между site/builder или
    между API1 и API2) везде получает ОДИН счётчик — как и реальная квота
    аккаунта Кинопоиска. Раньше копии считались отдельно: локально
    'оставалось' по лимиту на каждую, а общая реальная квота исчерпывалась
    в разы быстрее, и 429 прилетали неожиданно."""
    return "key:" + hashlib.sha256(str(key).strip().encode()).hexdigest()[:16]

def _init_usage_table():
    conn = _connect()

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS kp_api_usage (
            api_name TEXT PRIMARY KEY,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            exhausted INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_usage_history (
            api_name TEXT NOT NULL,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            exhausted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (api_name, day)
        )
        """
    )

    # Миграция на счётчики по значению ключа: старые строки вида
    # 'api1:site:0' привязаны к позициям и больше не читаются — удаляем.
    conn.execute("DELETE FROM kp_api_usage WHERE api_name NOT LIKE 'key:%'")
    conn.execute("DELETE FROM api_usage_history WHERE api_name NOT LIKE 'key:%'")

    conn.commit()
    conn.close()


_init_usage_table()


def _usage(name: str):
    """
    Получить usage конкретного ключа.

    name имеет вид:
        api1:builder:0
        api1:builder:1
        api1:site:0
        api2:builder:0
    """
    conn = _connect()

    row = conn.execute(
        """
        SELECT day, count, exhausted
        FROM kp_api_usage
        WHERE api_name=?
        """,
        (name,),
    ).fetchone()

    today = _today()

    if not row or row[0] != today:
        if row:
            # День сменился: до перезатирания заархивируем вчерашнюю
            # статистику в api_usage_history — иначе истории расхода
            # не существовало бы вовсе (строка просто перезаписывалась).
            conn.execute(
                """
                INSERT OR REPLACE INTO api_usage_history
                (api_name, day, count, exhausted)
                VALUES (?, ?, ?, ?)
                """,
                (name, row[0], int(row[1]), int(row[2])),
            )

        conn.execute(
            """
            INSERT OR REPLACE INTO kp_api_usage
            (api_name, day, count, exhausted)
            VALUES (?, ?, 0, 0)
            """,
            (name, today),
        )

        conn.commit()
        conn.close()

        return 0, False

    conn.close()

    return int(row[1]), bool(row[2])


def _consume(name: str, amount: int = 1):
    """Увеличить локальный счётчик запросов конкретного ключа."""
    conn = _connect()

    row = conn.execute(
        """
        SELECT day, count, exhausted
        FROM kp_api_usage
        WHERE api_name=?
        """,
        (name,),
    ).fetchone()

    today = _today()

    if not row or row[0] != today:
        if row:
            conn.execute(
                """
                INSERT OR REPLACE INTO api_usage_history
                (api_name, day, count, exhausted)
                VALUES (?, ?, ?, ?)
                """,
                (name, row[0], int(row[1]), int(row[2])),
            )
        count = amount
        exhausted = 0
    else:
        count = int(row[1]) + amount
        exhausted = int(row[2])

    conn.execute(
        """
        INSERT OR REPLACE INTO kp_api_usage
        (api_name, day, count, exhausted)
        VALUES (?, ?, ?, ?)
        """,
        (name, today, count, exhausted),
    )

    conn.commit()
    conn.close()


def _mark_exhausted(name: str):
    """Пометить только один конкретный ключ как исчерпанный."""
    count, _ = _usage(name)

    conn = _connect()

    conn.execute(
        """
        INSERT OR REPLACE INTO kp_api_usage
        (api_name, day, count, exhausted)
        VALUES (?, ?, ?, 1)
        """,
        (name, _today(), count),
    )

    conn.commit()
    conn.close()

# ---------------------------------------------------------------------------
# Админские операции с ключами (вызываются из main.py)
# ---------------------------------------------------------------------------

def reset_day(name: str) -> None:
    """Сбросить дневной счётчик конкретного ключа (name = api:pool:index).
    Для случая, когда админ знает, что локальный счётчик ошибся."""
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO kp_api_usage
            (api_name, day, count, exhausted)
            VALUES (?, ?, 0, 0)
            """,
            (name, _today()),
        )
        conn.commit()
    finally:
        conn.close()

def key_usage_name(api_name: str, pool: str, index: int) -> str | None:
    """Имя счётчика ключа по позиции в пуле — для админских эндпоинтов."""
    keys = api_keys(api_name, pool)
    if isinstance(index, int) and 0 <= index < len(keys):
        return _key_usage(keys[index])
    return None


def usage_history(days: int = 14) -> dict:
    """История расхода по дням. Архив пишется при смене дня в
    _usage/_consume, так что заполняется по мере работы сайта."""
    since = time.strftime(
        "%Y-%m-%d", time.gmtime(time.time() - max(1, days) * 86400)
    )
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT api_name, day, count FROM api_usage_history "
            "WHERE day >= ? ORDER BY day",
            (since,),
        ).fetchall()
    finally:
        conn.close()
    out: dict[str, list] = {}
    for name, day, count in rows:
        out.setdefault(name, []).append({"day": day, "count": int(count)})
    return out


async def test_key(api_name: str, pool: str, index: int) -> dict:
    """Проверка КОНКРЕТНОГО ключа живым запросом (в обход ротации).
    Запрос честно попадает в дневной счётчик этого ключа."""
    keys = api_keys(api_name, pool)
    if not isinstance(index, int) or index < 0 or index >= len(keys):
        return {"ok": False, "status": 0, "latency_ms": 0, "message": "Ключ не найден"}
    key = keys[index]
    url = (f"{API1_BASE}/api/v2.2/films/301" if api_name == "api1"
           else f"{API2_BASE}/v1.5/movie/301")
    usage_name = _key_usage(key)
    _consume(usage_name)
    t0 = time.perf_counter()
    try:
        client = await _get_http_client()
        resp = await client.get(url, headers={"X-API-KEY": key})
        latency = round((time.perf_counter() - t0) * 1000, 1)
        status = resp.status_code
        if status in (401, 402, 429):
            msg = {401: "Ключ недействителен",
                   402: "Ограничение тарифа/оплаты",
                   429: "Суточный лимит исчерпан"}.get(status, str(status))
            return {"ok": False, "status": status, "latency_ms": latency, "message": msg}
        message = "Ключ работает"
        if status == 404:
            message = "Ключ работает (404 — фильма нет, но авторизация прошла)"
        return {"ok": True, "status": status, "latency_ms": latency, "message": message}
    except Exception as exc:
        return {"ok": False, "status": 0,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "message": f"Сетевая ошибка: {exc}"}

# ---------------------------------------------------------------------------
# Key rotation
# ---------------------------------------------------------------------------

# Round-robin указатель для каждого пула.
# Благодаря ему 7 builder-ключей используются равномерно,
# а не сначала полностью один, потом второй и т.д.
_RR_CURSOR: dict[tuple[str, str], int] = {}

# Защита от одновременного выбора одного и того же ключа.
_KEY_LOCK = asyncio.Lock()


async def _pick_key(api_name: str, pool: str):
    """
    Выбрать следующий доступный ключ.

    Возвращает:
        (index, key, usage_name)

    или:
        (None, None, None)
    """
    keys = api_keys(api_name, pool)

    if not keys:
        return None, None, None

    limit = (
        API1_LIMIT
        if api_name == "api1"
        else API2_LIMIT
    )

    async with _KEY_LOCK:
        cursor_key = (api_name, pool)

        start = _RR_CURSOR.get(cursor_key, 0) % len(keys)

        for offset in range(len(keys)):
            idx = (start + offset) % len(keys)

            usage_name = _key_usage(keys[idx])

            count, exhausted = _usage(usage_name)

            if exhausted:
                continue

            if count >= limit:
                _mark_exhausted(usage_name)
                continue

            _RR_CURSOR[cursor_key] = (idx + 1) % len(keys)

            return idx, keys[idx], usage_name

    return None, None, None


def usage_status() -> dict:
    """
    Полный статус API1/API2, site/builder и каждого ключа.

    Важно:
    remaining — это локальный счётчик, а не число,
    которое API провайдера реально возвращает.
    """
    out = {}

    for api, limit in (
        ("api1", API1_LIMIT),
        ("api2", API2_LIMIT),
    ):
        pools = {}

        for pool in ("site", "builder"):
            keys = api_keys(api, pool)
            items = []

            for idx, key in enumerate(keys):
                used, exhausted = _usage(_key_usage(key))

                remaining = max(0, limit - used)

                items.append(
                    {
                        "index": idx + 1,
                        "used": used,
                        "limit": limit,
                        "remaining": remaining,
                        "exhausted": exhausted or remaining <= 0,
                    }
                )

            pools[pool] = {
                "configured": bool(keys),
                "keys": items,
                "total_limit": limit * len(keys),
                "total_used": sum(
                    x["used"] for x in items
                ),
                "total_remaining": sum(
                    x["remaining"] for x in items
                ),
                "exhausted": (
                    bool(items)
                    and all(
                        x["exhausted"]
                        for x in items
                    )
                ),
            }

        out[api] = pools

    return out


# ---------------------------------------------------------------------------
# HTTP request with automatic key rotation
# ---------------------------------------------------------------------------

async def _request(
    api_name: str,
    method: str,
    url: str,
    pool: str = "site",
    **kwargs,
):
    """
    Единая точка API-запросов.

    Главное отличие от старой версии:

    - каждый pool имеет собственный набор ключей;
    - ключи выбираются round-robin;
    - если конкретный ключ получает 401/402/429,
      он помечается exhausted и запрос повторяется
      с другим ключом;
    - builder не прекращает работу из-за первого плохого ключа;
    - exhausted возвращается только когда весь пул
      действительно закончился.

    Возвращает:
        (httpx.Response | None, state)

    state:
        ok
        exhausted
        unavailable
        network
        error
    """
    keys = api_keys(api_name, pool)

    if not keys:
        return None, "unavailable"

    headers = dict(
        kwargs.pop("headers", {}) or {}
    )

    # X-API-KEY будет установлен ниже для каждого конкретного ключа.

    tried: set[int] = set()
    last_network_error = None

    max_key_attempts = len(keys)

    for _ in range(max_key_attempts):
        idx, key, usage_name = await _pick_key(
            api_name,
            pool,
        )

        if key is None:
            break

        if idx in tried:
            break

        tried.add(idx)

        request_headers = dict(headers)
        request_headers["X-API-KEY"] = key

        # Считаем каждый фактически начатый API-запрос.
        _consume(usage_name)

        for retry in range(REQUEST_RETRIES + 1):
            try:
                client = await _get_http_client()

                resp = await client.request(
                    method,
                    url,
                    headers=request_headers,
                    **kwargs,
                )

                status = resp.status_code

                # Успешный HTTP-ответ или обычная ошибка endpoint.
                #
                # 404, 400, 500 и т.п. НЕ означают автоматически,
                # что ключ умер. Вызывающий код сам решает,
                # что делать с таким ответом.
                if status not in (401, 402, 403, 429):
                    return resp, "ok"

                # 429 — rate limit / quota.
                # 401 — ключ недействителен.
                # 402 — ограничение тарифа/оплаты.
                #
                # В этих случаях конкретный ключ больше не используем
                # сегодня и сразу переходим к следующему.
                if status in (401, 402, 429):
                    logger.warning(
                        "[%s/%s] key #%s получил HTTP %s, "
                        "переключаемся на следующий ключ",
                        api_name,
                        pool,
                        idx + 1,
                        status,
                    )

                    _mark_exhausted(usage_name)

                    break

                # 403 не всегда означает суточный лимит:
                # это может быть запрещённый endpoint.
                #
                # Но для текущего запроса пробуем другой ключ.
                logger.warning(
                    "[%s/%s] key #%s получил HTTP 403, "
                    "пробуем следующий ключ",
                    api_name,
                    pool,
                    idx + 1,
                )

                # Не помечаем 403 exhausted навсегда.
                break

            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_network_error = exc

                if retry < REQUEST_RETRIES:
                    await asyncio.sleep(
                        RETRY_DELAY * (retry + 1)
                    )
                    continue

                logger.warning(
                    "[%s/%s] network error with key #%s: %s",
                    api_name,
                    pool,
                    idx + 1,
                    exc,
                )

                break

            except Exception as exc:
                logger.exception(
                    "[%s/%s] unexpected error with key #%s: %s",
                    api_name,
                    pool,
                    idx + 1,
                    exc,
                )

                return None, "error"

    # Все доступные ключи закончились.
    #
    # Важный момент: проверяем именно текущий пул.
    # Поэтому 7 builder-ключей не могут быть "завершены"
    # из-за состояния site-ключей.
    remaining_keys = api_keys(api_name, pool)

    if remaining_keys:
        all_exhausted = True

        limit = (
            API1_LIMIT
            if api_name == "api1"
            else API2_LIMIT
        )

        for i in range(len(remaining_keys)):
            count, exhausted = _usage(_key_usage(remaining_keys[i]))

            if not exhausted and count < limit:
                all_exhausted = False
                break

        if all_exhausted:
            return None, "exhausted"

    if last_network_error is not None:
        return None, "network"

    return None, "unavailable"


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def _media_type(item: dict) -> str:
    """
    Определить тип контента.

    API1 обычно отдаёт type:
      FILM
      TV_SERIES
      TV_SHOW
      MINI_SERIES
      VIDEO
    """
    value = str(
        item.get("type")
        or item.get("typeNumber")
        or ""
    ).upper()

    if value in {
        "TV_SERIES",
        "TV_SHOW",
        "MINI_SERIES",
        "SERIES",
        "SERIAL",
    }:
        return "tv"

    return "movie"


def _rating(item: dict, *keys: str):
    for key in keys:
        value = item.get(key)

        if value is None:
            continue

        try:
            value = float(value)

            if value > 0:
                return value
        except (TypeError, ValueError):
            pass

    return None


def _names_from_v2(item: dict) -> list[str]:
    names = []

    for key in (
        "nameRu",
        "nameEn",
        "nameOriginal",
    ):
        value = item.get(key)

        if value and value not in names:
            names.append(str(value))

    for entry in item.get("name") or []:
        if isinstance(entry, dict):
            value = (
                entry.get("name")
                or entry.get("title")
            )
        else:
            value = entry

        if value and value not in names:
            names.append(str(value))

    return names


def _normalize_api1(item: dict) -> dict:
    """
    Привести ответ Kinopoisk API Unofficial
    к единому формату MediaServer.
    """
    kp_id = (
        item.get("kinopoiskId")
        or item.get("kinopoisk_id")
        or item.get("filmId")  # v2.1 search-by-keyword отдаёт filmId, а не kinopoiskId
        or item.get("id")
    )

    names = _names_from_v2(item)

    poster = (
        item.get("posterUrl")
        or item.get("posterUrlPreview")
        or item.get("poster")
    )

    year = item.get("year")

    if year is None:
        year = item.get("startYear")

    rating_kp = _rating(
        item,
        "ratingKinopoisk",
        "rating",
        "kpRating",
    )

    rating_imdb = _rating(
        item,
        "ratingImdb",
        "imdbRating",
    )

    return {
        "id": str(kp_id) if kp_id is not None else None,
        # ФИКС корня: каталог ожидает kinopoiskId, а нормализатор отдавал только
        # id/kp_id — все записи сборщика получали синтетический canonical_id
        # (источник краха UNIQUE и записей «без kinopoisk_id»).
        "kinopoiskId": str(kp_id) if kp_id is not None else "",
        "imdbId": str(item.get("imdbId") or ""),
        "kp_id": int(kp_id) if str(kp_id).isdigit() else kp_id,
        "title": (
            item.get("nameRu")
            or item.get("nameOriginal")
            or item.get("nameEn")
            or (names[0] if names else "")
        ),
        "original_title": (
            item.get("nameOriginal")
            or item.get("nameEn")
            or ""
        ),
        "names": names,
        "year": year,
        "type": _media_type(item),
        "poster": poster,
        "poster_url": poster,
        "rating_kp": rating_kp,
        "rating_imdb": rating_imdb,
        "rating_tmdb": None,
        "description": (
            item.get("description")
            or item.get("shortDescription")
            or ""
        ),
        "genres": [
            x.get("genre")
            for x in (item.get("genres") or [])
            if isinstance(x, dict) and x.get("genre")
        ],
        "countries": [
            x.get("country")
            for x in (item.get("countries") or [])
            if isinstance(x, dict) and x.get("country")
        ],
        "raw": item,
    }


def _nested(value: Any, *keys: str):
    current = value

    for key in keys:
        if not isinstance(current, dict):
            return None

        current = current.get(key)

    return current


def _normalize_api2(item: dict) -> dict:
    """Привести ответ poiskkino к тому же формату."""
    kp_id = (
        item.get("id")
        or item.get("kinopoiskId")
        or item.get("kinopoisk_id")
        or _nested(item, "kinopoisk", "id")
    )

    title = (
        item.get("name")
        or item.get("title")
        or item.get("nameRu")
        or item.get("nameOriginal")
        or ""
    )

    original_title = (
        item.get("originalName")
        or item.get("originalTitle")
        or item.get("nameOriginal")
        or ""
    )

    poster = (
        item.get("posterUrl")
        or item.get("poster")
        or _nested(item, "poster", "url")
        or _nested(item, "poster", "previewUrl")
    )

    year = (
        item.get("year")
        or item.get("releaseYear")
        or _nested(item, "releaseDate", "year")
    )

    rating_kp = _rating(
        item,
        "ratingKinopoisk",
        "kinopoiskRating",
        "kpRating",
    )

    rating_imdb = _rating(
        item,
        "ratingImdb",
        "imdbRating",
    )

    names = []

    for value in (
        title,
        original_title,
        item.get("nameEn"),
        item.get("nameRu"),
    ):
        if value and value not in names:
            names.append(str(value))

    genres = item.get("genres") or []

    normalized_genres = []

    for genre in genres:
        if isinstance(genre, dict):
            value = (
                genre.get("genre")
                or genre.get("name")
                or genre.get("title")
            )
        else:
            value = genre

        if value:
            normalized_genres.append(str(value))

    return {
        "id": str(kp_id) if kp_id is not None else None,
        "kinopoiskId": str(kp_id) if kp_id is not None else "",
        "imdbId": str(item.get("imdbId") or _nested(item, "externalId", "imdb") or ""),
        "kp_id": int(kp_id) if str(kp_id).isdigit() else kp_id,
        "title": title,
        "original_title": original_title,
        "names": names,
        "year": year,
        "type": (
            "tv"
            if str(
                item.get("type")
                or item.get("typeName")
                or ""
            ).lower()
            in {
                "tv",
                "series",
                "tv_series",
                "serial",
            }
            else "movie"
        ),
        "poster": poster,
        "poster_url": poster,
        "rating_kp": rating_kp,
        "rating_imdb": rating_imdb,
        "rating_tmdb": _rating(
            item,
            "ratingTmdb",
            "tmdbRating",
        ),
        "description": (
            item.get("description")
            or item.get("shortDescription")
            or ""
        ),
        "genres": normalized_genres,
        "countries": [],
        "raw": item,
    }


def normalize_title_local(title: str) -> str:
    """
    Нормализация названия для локального сравнения.
    """
    title = str(title or "").lower()

    title = re.sub(
        r"[^\w\s]+",
        " ",
        title,
        flags=re.UNICODE,
    )

    title = re.sub(
        r"\s+",
        " ",
        title,
    ).strip()

    return title


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class KinoPoiskProvider:
    name = "kinopoisk"

    # -------------------------
    # API1
    # -------------------------

    async def _search_api1(
        self,
        keyword: str,
        page: int = 1,
        pool: str = "site",
    ) -> list[dict]:
        url = (
            f"{API1_BASE}/api/v2.1/films/"
            "search-by-keyword"
        )

        params = {
            "keyword": keyword,
            "page": page,
        }

        resp, state = await _request(
            "api1",
            "GET",
            url,
            pool=pool,
            params=params,
        )

        if resp is None:
            return []

        if resp.status_code >= 400:
            return []

        try:
            data = resp.json()
        except Exception:
            return []

        items = (
            data.get("films")
            or data.get("items")
            or []
        )

        return [
            _normalize_api1(x)
            for x in items
            if isinstance(x, dict)
        ]

    async def _fetch_api1(
        self,
        kp_id: int | str,
        pool: str = "site",
    ):
        url = (
            f"{API1_BASE}/api/v2.2/films/"
            f"{kp_id}"
        )

        resp, state = await _request(
            "api1",
            "GET",
            url,
            pool=pool,
        )

        if resp is None:
            return None, state

        if resp.status_code == 404:
            return None, "not_found"

        if resp.status_code >= 400:
            return None, "http_error"

        try:
            data = resp.json()
        except Exception:
            return None, "invalid_json"

        if not isinstance(data, dict):
            return None, "invalid_json"

        return _normalize_api1(data), "ok"

    # -------------------------
    # API2
    # -------------------------

    async def _search_api2(
        self,
        keyword: str,
        page: int = 1,
    ) -> list[dict]:
        url = f"{API2_BASE}/v1.5/movie/search"

        params = {
            "keyword": keyword,
            "page": page,
        }

        resp, state = await _request(
            "api2",
            "GET",
            url,
            pool="site",
            params=params,
        )

        if resp is None:
            return []

        if resp.status_code >= 400:
            return []

        try:
            data = resp.json()
        except Exception:
            return []

        if isinstance(data, dict):
            items = (
                data.get("items")
                or data.get("films")
                or data.get("results")
                or []
            )
        elif isinstance(data, list):
            items = data
        else:
            items = []

        return [
            _normalize_api2(x)
            for x in items
            if isinstance(x, dict)
        ]

    async def _fetch_api2(
        self,
        kp_id: int | str,
        pool: str = "site",
    ):
        url = (
            f"{API2_BASE}/v1.5/movie/"
            f"{kp_id}"
        )

        resp, state = await _request(
            "api2",
            "GET",
            url,
            pool=pool,
        )

        if resp is None:
            return None, state

        if resp.status_code == 404:
            return None, "not_found"

        if resp.status_code >= 400:
            return None, "http_error"

        try:
            data = resp.json()
        except Exception:
            return None, "invalid_json"

        if not isinstance(data, dict):
            return None, "invalid_json"

        return _normalize_api2(data), "ok"

    # -------------------------
    # Public search
    # -------------------------

    async def search(
        self,
        query: str,
        page: int = 1,
        limit: int = 20,
    ) -> list[dict]:
        query = str(query or "").strip()

        if not query:
            return []

        results = []

        try:
            results.extend(
                await self._search_api1(
                    query,
                    page=page,
                )
            )
        except Exception:
            logger.exception(
                "[kp] API1 search failed"
            )

        if len(results) < limit:
            try:
                api2_results = await self._search_api2(
                    query,
                    page=page,
                )

                seen = {
                    x.get("kp_id")
                    for x in results
                    if x.get("kp_id") is not None
                }

                for item in api2_results:
                    item_id = item.get("kp_id")

                    if (
                        item_id is not None
                        and item_id in seen
                    ):
                        continue

                    results.append(item)

                    if item_id is not None:
                        seen.add(item_id)

                    if len(results) >= limit:
                        break

            except Exception:
                logger.exception(
                    "[kp] API2 search failed"
                )

        return results[:limit]

    # -------------------------
    # Resolve
    # -------------------------

    async def resolve(
        self,
        kp_id: int | str,
    ) -> dict | None:
        item, state = await self._fetch_api1(
            kp_id,
            pool="site",
        )

        if item is not None:
            return item

        item, state2 = await self._fetch_api2(
            kp_id,
            pool="site",
        )

        if item is not None:
            return item

        return None

    async def resolve_by_title(
        self,
        title: str,
        year: str = "",
        media_type: str = "",
        pool: str = "site",
    ) -> dict | None:
        """Найти карточку Кинопоиска по НАЗВАНИЮ: поиск по ключевому слову +
        выбор лучшего совпадения (название/год/тип). Возвращает нормализованную
        карточку или None.

        ФИКС: main.py раньше звал resolve(title, ...) — а resolve() принимает
        kp_id; вызов с тремя аргументами падал с TypeError, эндпоинт
        resolve-sources отдавал 500, и тайтлы без kinopoisk_id «не имели
        плееров»."""
        title = str(title or "").strip()
        if not title:
            return None
        try:
            results = await self._search_api1(title, page=1, pool=pool)
        except Exception:
            logger.exception("[kp] resolve_by_title failed")
            return None
        if not isinstance(results, list) or not results:
            return None
        qn = normalize_title_local(title)
        want_year = str(year or "")[:4]
        t = str(media_type or "").lower()
        want_tv = ("serial" in t) or ("сериал" in t)
        want_movie = ("film" in t) or ("фильм" in t)

        def score(c: dict) -> int:
            s = 0
            cn = normalize_title_local(str(c.get("title") or ""))
            on = normalize_title_local(str(c.get("original_title") or ""))
            if qn and (cn == qn or on == qn):
                s += 100
            elif qn and (cn and (qn in cn or cn in qn) or on and (qn in on or on in qn)):
                s += 40
            cy = str(c.get("year") or "")[:4]
            if want_year and cy:
                if cy == want_year:
                    s += 25
                elif cy.isdigit() and want_year.isdigit() and abs(int(cy) - int(want_year)) <= 1:
                    s += 5
                else:
                    s -= 60
            ct = str(c.get("type") or "")
            if want_tv and ct != "tv":
                s -= 30
            if want_movie and ct != "movie":
                s -= 30
            return s

        best, best_score = None, 0
        for c in results:
            if not isinstance(c, dict) or not c.get("kinopoiskId"):
                continue
            sc = score(c)
            if sc > best_score:
                best, best_score = c, sc
        return best if best and best_score >= 60 else None

    # -------------------------
    # Details
    # -------------------------

    async def details(
        self,
        kp_id: int | str,
    ) -> dict | None:
        item, state = await self._fetch_api1(
            kp_id,
            pool="site",
        )

        if item is not None:
            return item

        item, state2 = await self._fetch_api2(
            kp_id,
            pool="site",
        )

        if item is not None:
            return item

        return None

    # -------------------------
    # Extra: сотрудники / бокс-офис / трейлеры / похожие / премьеры
    # -------------------------

    async def _get_api1_json(
        self,
        url: str,
        params: dict | None = None,
        pool: str = "site",
    ):
        """GET к API1. None = сеть/квота (данные неизвестны),
        {} / [] = эндпоинт ответил, но данных нет (можно кэшировать)."""
        resp, state = await _request(
            "api1",
            "GET",
            url,
            pool=pool,
            params=params,
        )

        if resp is None:
            return None

        if resp.status_code >= 400:
            return {}

        try:
            return resp.json()
        except Exception:
            return {}

    async def staff(self, kp_id: int | str) -> list[dict] | None:
        """Съёмочная группа и актёры (professionsKey: DIRECTOR, WRITER,
        PRODUCER, OPERATOR, COMPOSER, PAINTER, EDITOR, ACTOR...)."""
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v1/staff",
            params={"filmId": str(kp_id)},
        )

        if data is None:
            return None

        out = []

        for p in data if isinstance(data, list) else []:
            if not isinstance(p, dict):
                continue

            out.append({
                "staffId": p.get("staffId") or "",
                "nameRu": p.get("nameRu") or "",
                "nameEn": p.get("nameEn") or "",
                "posterUrl": p.get("posterUrl") or "",
                "professionKey": p.get("professionKey") or "",
                "professionText": p.get("professionText") or "",
            })

        return out

    async def box_office(self, kp_id: int | str) -> dict | None:
        """{'BUDGET': (amount, symbol), 'WORLD': ..., 'USA': ..., 'RUS': ...}"""
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v2.2/films/{kp_id}/box_office",
        )

        if data is None:
            return None

        out: dict = {}

        for it in (data.get("items") or []) if isinstance(data, dict) else []:
            if not isinstance(it, dict):
                continue

            try:
                amount = int(it.get("amount"))
            except (TypeError, ValueError):
                continue

            out[str(it.get("type") or "").upper()] = (
                amount,
                str(it.get("symbol") or "$"),
            )

        return out

    async def videos(self, kp_id: int | str) -> list[dict] | None:
        """Трейлеры. Кинопоиск отдаёт два вида ссылок: прямые YouTube и
        встроенные виджеты widgets.kinopoisk.ru (у новых тайтлов — ТОЛЬКО
        виджеты, YouTube-фильтр превращал их в пустой список). Берём оба
        вида, лучшие — первыми: дублированные трейлеры, затем обычные,
        в конец — казахские/узбекские и «О съёмках»/«Превью»."""
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v2.2/films/{kp_id}/videos",
        )

        if data is None:
            return None

        out = []
        for v in (data.get("items") or []) if isinstance(data, dict) else []:
            if not isinstance(v, dict):
                continue
            url = str(v.get("url") or "")
            site = str(v.get("site") or "").upper()
            if not url or site not in ("YOUTUBE", "KINOPOISK_WIDGET"):
                continue
            out.append({"url": url, "name": v.get("name") or "", "site": site})

        def rank(v: dict) -> tuple:
            name = str(v.get("name") or "").lower()
            junk = any(w in name for w in ("съёмках", "съемках", "превью", "фрагмент"))
            dub = "дублирован" in name or "дубляж" in name
            foreign = any(w in name for w in ("казахск", "узбекск", "english"))
            return (1 if junk else 0,
                    0 if dub else 1,
                    1 if foreign else 0,
                    0 if v.get("site") == "YOUTUBE" else 1)

        out.sort(key=rank)
        return out

    async def similars(self, kp_id: int | str) -> list[dict] | None:
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v2.2/films/{kp_id}/similars",
        )

        if data is None:
            return None

        out = []

        for s in (data.get("items") or []) if isinstance(data, dict) else []:
            if not isinstance(s, dict):
                continue

            fid = str(s.get("filmId") or "").strip()

            if fid:
                out.append({
                    "filmId": fid,
                    "nameRu": s.get("nameRu") or "",
                    "nameEn": s.get("nameEn") or "",
                })

        return out

    async def distributions(self, kp_id: int | str) -> list[dict] | None:
        """Даты премьер: [{'type': 'WORLD'|'RUSSIA', 'date': '2026-07-27...'}]."""
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v2.2/films/{kp_id}/distributions",
        )

        if data is None:
            return None

        out = []

        for d in (data.get("items") or []) if isinstance(data, dict) else []:
            if isinstance(d, dict):
                out.append({
                    "type": str(d.get("type") or "").upper(),
                    "date": str(d.get("date") or ""),
                })

        return out

    async def staff_details(self, staff_id: int | str) -> dict | None:
        """Полная карточка человека + ВСЯ его фильмография (films)."""
        data = await self._get_api1_json(f"{API1_BASE}/api/v1/staff/{staff_id}")
        if data is None:
            return None
        raw_facts = data.get("facts")
        if isinstance(raw_facts, list):
            raw_facts = "\n\n".join(str(x) for x in raw_facts if x)
        films = []
        for f in (data.get("films") or []):
            if not isinstance(f, dict):
                continue
            fid = str(f.get("filmId") or "").strip()
            if fid:
                films.append({
                    "filmId": fid,
                    "nameRu": f.get("nameRu") or "",
                    "nameEn": f.get("nameEn") or "",
                    "rating": _rating(f, "rating", "ratingKinopoisk"),
                    "professionKey": f.get("professionKey") or "",
                    "description": f.get("description") or "",
                })
        return {
            "staffId": data.get("staffId") or "",
            "nameRu": data.get("nameRu") or "",
            "nameEn": data.get("nameEn") or "",
            "posterUrl": data.get("posterUrl") or "",
            "profession": data.get("profession") or "",
            "birthDate": data.get("birthDate") or "",
            "deathDate": data.get("deathDate") or "",
            "facts": raw_facts or "",
            "growth": data.get("growth") or "",
            "birthPlace": data.get("birthPlace") or "",
            "films": films,
        }

    async def search_persons(self, name: str, page: int = 1) -> list[dict] | None:
        """Поиск людей по имени: /api/v1/persons?name=...
        list — КП ответил (возможно, пустой); None — метод недоступен/сеть.
        Идёт МИМО ротатора ключей: 402/403 от платного метода не должны
        помечать ключи исчерпанными."""
        keys = api_keys("api1", "site")
        if not keys:
            return None
        key = keys[0]
        try:
            client = await _get_http_client()
            resp = await client.get(
                f"{API1_BASE}/api/v1/persons",
                params={"name": name, "page": page},
                headers={"X-API-KEY": key},
            )
        except Exception as exc:
            logger.warning("[kp] persons network error: %s", exc)
            return None
        if resp.status_code in (401, 402, 403, 429):
            logger.warning("[kp] persons HTTP %s — метод недоступен на этом тарифе?",
                           resp.status_code)
            return None
        if resp.status_code >= 400:
            return []
        try:
            _consume(_key_usage(key))  # честный учёт: успешный запрос тратит квоту
        except Exception:
            pass
        try:
            data = resp.json()
        except Exception:
            return None
        out = []
        for p in ((data or {}).get("items") or []):
            if not isinstance(p, dict):
                continue
            # реальный HTTP-эндпоинт отдаёт kinopoiskId (проверено curl'ом 22.09)
            sid = str(p.get("staffId") or p.get("kinopoiskId") or "").strip()
            if sid:
                out.append({
                    "staffId": sid,
                    "nameRu": p.get("nameRu") or "",
                    "nameEn": p.get("nameEn") or "",
                    "posterUrl": p.get("posterUrl") or "",
                    "profession": p.get("profession") or "",
                })
        return out

    async def sequels(self, kp_id: int | str) -> list[dict] | None:
        """Сиквелы, приквелы, спин-оффы. Эндпоинт живёт только в v2.1.
        Фильтр: оставляем лишь однозначные связи (SEQUEL/PREQUEL/FRESH/
        REMAKE/SPIN_OFF). ANOTHER и пустой relation сайт КП не показывает —
        из-за них у нас появлялись «лишние» сиквелы."""
        data = await self._get_api1_json(
            f"{API1_BASE}/api/v2.1/films/{kp_id}/sequels_and_prequels")
        if data is None:
            return None
        keep = {"SEQUEL", "PREQUEL", "FRESH", "REMAKE", "SPIN_OFF"}
        out = []
        for s in data if isinstance(data, list) else []:
            if not isinstance(s, dict):
                continue
            fid = str(s.get("filmId") or "").strip()
            rel = str(s.get("relationType") or s.get("relation") or "").upper()
            if not fid or rel not in keep:
                continue
            out.append({
                "filmId": fid,
                "nameRu": s.get("nameRu") or "",
                "nameEn": s.get("nameEn") or "",
                "poster": s.get("posterUrl") or "",
                "relation": rel,
            })
        return out

    # -------------------------
    # Status
    # -------------------------

    def status(self) -> dict:
        return usage_status()

    # -------------------------
    # Reload keys
    # -------------------------

    def reload_keys(self):
        """
        Перезагрузить api_keys.json без перезапуска процесса.
        """
        global KEYS
        global ADMIN_PASSWORD
        global ADMIN_SECRET
        global TMDB_KEY
        global LIMITS
        global API1_LIMIT
        global API2_LIMIT

        KEYS = load_keys()

        ADMIN_PASSWORD = str(
            (KEYS.get("admin") or {}).get("password")
            or ""
        )

        ADMIN_SECRET = str(
            (KEYS.get("admin") or {}).get("secret")
            or "insecure-change-me"
        )

        TMDB_KEY = str(
            KEYS.get("tmdb") or ""
        )

        LIMITS = KEYS.get("limits") or {}

        API1_LIMIT = int(
            LIMITS.get("api1_daily", 500)
        )

        API2_LIMIT = int(
            LIMITS.get("api2_daily", 200)
        )

        logger.info(
            "[keys] конфигурация ключей перезагружена: "
            "api1 site=%s builder=%s; "
            "api2 site=%s builder=%s",
            len(api_keys("api1", "site")),
            len(api_keys("api1", "builder")),
            len(api_keys("api2", "site")),
            len(api_keys("api2", "builder")),
        )


def pool_exhausted(api_name: str, pool: str) -> bool:
    """True, если в пуле нет ключей или все исчерпаны (счётчики общие по
    значению ключа). Нужно сборщику, чтобы отличить «не нашли» от «спрашивать
    больше нельзя» и вовремя уйти в паузу по квоте."""
    keys = api_keys(api_name, pool)
    if not keys:
        return True
    limit = API1_LIMIT if api_name == "api1" else API2_LIMIT
    for key in keys:
        used, exhausted = _usage(_key_usage(key))
        if not exhausted and used < limit:
            return False
    return True


provider = KinoPoiskProvider()


def reload_keys() -> None:
    """Модульная обёртка: main.py вызывает kpm.reload_keys() без класса."""
    provider.reload_keys()


__all__ = [
    "KinoPoiskProvider",
    "provider",
    "api_keys",
    "usage_status",
    "normalize_title_local",
    "close_http_client",
    "ADMIN_PASSWORD",
    "ADMIN_SECRET",
    "TMDB_KEY",
    "API1_LIMIT",
    "API2_LIMIT",
]