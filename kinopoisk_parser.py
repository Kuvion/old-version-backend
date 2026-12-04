import os
import asyncio
import httpx
import logging
from difflib import SequenceMatcher
import re

logger = logging.getLogger(__name__)

# Лучше вынести ключ в переменную окружения, но оставляем дефолт для обратной совместимости
KINOPOISK_API_KEY = os.getenv("KINOPOISK_API_KEY", "")
BASE_URL = "https://kinopoiskapiunofficial.tech"
HEADERS = {
    "X-API-KEY": KINOPOISK_API_KEY,
    "Content-Type": "application/json",
}

# Если бэкенд крутится на компьютере/сервере, откуда напрямую до
# kinopoiskapiunofficial.tech плохо доходит (типичная история для РФ-подключений
# без VPN — сайт открывается через VPN мгновенно, а без него запросы либо висят,
# либо рвутся), можно НЕ включать VPN на весь ПК, а прописать прокси только для
# этих конкретных запросов через переменную окружения, например:
#   KINOPOISK_PROXY_URL=socks5://127.0.0.1:1080
#   KINOPOISK_PROXY_URL=http://127.0.0.1:8080
# Если переменная не задана, используется обычное прямое соединение (или системный
# HTTPS_PROXY/ALL_PROXY, если он выставлен — httpx подхватывает его сам).
KINOPOISK_PROXY = os.getenv("KINOPOISK_PROXY_URL") or None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=HEADERS, timeout=10.0, proxy=KINOPOISK_PROXY)


async def _get_with_retry(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response | None:
    """
    До 2 попыток с короткой паузой: судя по логам, проблема с доступом до
    Кинопоиска у части пользователей — не полная блокировка, а обрывы/таймауты
    (без VPN всё равно иногда проходит), так что один быстрый повтор часто
    вытаскивает запрос, который иначе молча завершился бы пустым результатом.
    """
    for attempt in range(2):
        try:
            resp = await client.get(url, **kwargs)
            return resp
        except (httpx.TransportError, httpx.TimeoutException) as e:
            logger.warning(f"[kinopoisk] request failed (attempt {attempt + 1}/2) {url}: {e}")
            if attempt == 0:
                await asyncio.sleep(0.6)
    return None


def _media_type(film_type: str) -> str:
    film_type = (film_type or "").upper()
    return "Сериал" if film_type in ("TV_SERIES", "MINI_SERIES", "TV_SHOW") else "Фильм"


def _parse_rating(raw):
    """Поле rating у search-by-keyword может быть '7.9' или '99%' (для ещё не вышедших)."""
    if not raw:
        return None
    raw = str(raw)
    if "%" in raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


async def search_kinopoisk(query: str, limit: int = 5) -> list:
    """
    Поиск фильмов по ключевому слову.

    Используем выделенный поисковый эндпоинт /api/v2.1/films/search-by-keyword —
    он предназначен именно для полнотекстового поиска по названию и, в отличие от
    /api/v2.2/films?keyword=..., не является простым фильтром по подстроке, а
    возвращает результаты по релевантности. Это даёт заметно более точные совпадения.
    """
    if not query:
        return []

    url = f"{BASE_URL}/api/v2.1/films/search-by-keyword"
    params = {"keyword": query, "page": 1}

    async with _client() as client:
        try:
            resp = await _get_with_retry(client, url, params=params)
            if resp is None:
                logger.warning(f"[kinopoisk] search unreachable after retry q={query!r}")
                return []
            if resp.status_code != 200:
                logger.warning(f"[kinopoisk] search status={resp.status_code} q={query!r}")
                return []
            data = resp.json()
            results = []
            for film in (data.get("films") or [])[:limit]:
                kp_id = film.get("filmId")
                if not kp_id:
                    continue
                genres = [
                    g.get("genre")
                    for g in film.get("genres", [])
                    if isinstance(g, dict) and g.get("genre")
                ]
                poster = film.get("posterUrl", "") or film.get("posterUrlPreview", "")
                if poster and "no-poster" in poster:
                    # это собственная заглушка Кинопоиска "постера нет" — отдавать её
                    # смысла нет, пусть фронтенд покажет свой плейсхолдер
                    poster = ""
                results.append({
                    "id": str(kp_id),
                    "kinopoiskId": str(kp_id),
                    "imdbId": "",
                    "title": film.get("nameRu") or film.get("nameEn") or "",
                    "original_title": film.get("nameEn") or "",
                    "year": str(film.get("year", "")) if film.get("year") else "",
                    "type": _media_type(film.get("type")),
                    "poster": poster,
                    "cover": "",
                    "description": film.get("description") or "",
                    "genres": genres,
                    "rating": _parse_rating(film.get("rating")),
                    "rating_imdb": film.get("ratingImdb"),
                    "source": "kinopoisk",
                })
            return results
        except Exception as e:
            logger.error(f"[kinopoisk] Search failed: {e}")
            return []


async def _search_kinopoisk_by_year(title: str, year: str, limit: int = 10) -> list:
    """
    Дополнительный, более точный путь поиска: эндпоинт /api/v2.2/films умеет
    принимать одновременно keyword И диапазон года выпуска (yearFrom/yearTo) —
    так Кинопоиск сам отсеивает по году то, что явно не подходит, в т.ч. многие
    пустые тех.дубли/анонсы, у которых год обычно вообще не указан.
    """
    if not title or not year:
        return []
    try:
        y = int(year)
    except ValueError:
        return []

    url = f"{BASE_URL}/api/v2.2/films"
    params = {"keyword": title, "yearFrom": y - 1, "yearTo": y + 1, "page": 1}

    async with _client() as client:
        try:
            resp = await _get_with_retry(client, url, params=params)
            if resp is None or resp.status_code != 200:
                return []
            data = resp.json()
            results = []
            for film in (data.get("items") or [])[:limit]:
                kp_id = film.get("kinopoiskId")
                if not kp_id:
                    continue
                genres = [
                    g.get("genre")
                    for g in film.get("genres", [])
                    if isinstance(g, dict) and g.get("genre")
                ]
                poster = film.get("posterUrl", "") or film.get("posterUrlPreview", "")
                if poster and "no-poster" in poster:
                    poster = ""
                results.append({
                    "id": str(kp_id),
                    "kinopoiskId": str(kp_id),
                    "imdbId": film.get("imdbId") or "",
                    "title": film.get("nameRu") or film.get("nameEn") or film.get("nameOriginal") or "",
                    "original_title": film.get("nameOriginal") or film.get("nameEn") or "",
                    "year": str(film.get("year", "")) if film.get("year") else "",
                    "type": _media_type(film.get("type")),
                    "poster": poster,
                    "cover": "",
                    "description": "",
                    "genres": genres,
                    "rating": film.get("ratingKinopoisk"),
                    "rating_imdb": film.get("ratingImdb"),
                    "source": "kinopoisk",
                })
            return results
        except Exception as e:
            logger.error(f"[kinopoisk] year-filtered search failed: {e}")
            return []


def _normalize_match_title(value: str) -> str:
    if not value:
        return ""
    return re.sub(r"[^\wа-яА-ЯёЁ]", "", str(value).lower())


def _title_similarity(query: str, candidate: dict) -> int:
    """0..100 — совпадение названия/оригинального названия."""
    q = _normalize_match_title(query)
    if not q:
        return 0

    names = []
    for field in ("title", "original_title"):
        value = _normalize_match_title(candidate.get(field, ""))
        if value and value not in names:
            names.append(value)

    best = 0
    for name in names:
        if name == q:
            best = max(best, 100)
        elif name.startswith(q):
            best = max(best, 92)
        elif q in name:
            best = max(best, 84)
        elif name in q:
            best = max(best, 76)
        else:
            best = max(best, int(SequenceMatcher(None, q, name).ratio() * 70))
    return best


async def find_kp_id_by_title(title: str, year: str = "", media_type: str = "") -> dict:
    """
    Безопасно резолвит Kinopoisk ID для Kinobox.

    Сначала учитывается фактическое совпадение названия, затем год и тип,
    и только после этого полнота карточки. Это не позволяет записи с похожим
    годом/типом, но другим названием, случайно победить правильный результат.
    """
    if not title:
        return {}

    candidates = await search_kinopoisk(title, limit=10)

    if year:
        filtered = await _search_kinopoisk_by_year(title, year, limit=10)
        seen_ids = {c["kinopoiskId"] for c in candidates}
        for c in filtered:
            if c["kinopoiskId"] not in seen_ids:
                candidates.append(c)
                seen_ids.add(c["kinopoiskId"])

    if not candidates:
        return {}

    def quality_score(c: dict) -> int:
        return (
            (2 if c.get("year") else 0)
            + (2 if c.get("poster") else 0)
            + (1 if c.get("description") else 0)
            + (1 if c.get("genres") else 0)
        )

    def score(c: dict) -> int:
        title_score = _title_similarity(title, c)
        if title_score < 55:
            return -10_000

        total = title_score * 10
        c_year = c.get("year")

        if year and c_year:
            try:
                diff = abs(int(c_year) - int(year))
                if diff == 0:
                    total += 180
                elif diff == 1:
                    total += 60
                else:
                    total -= min(180, diff * 30)
            except ValueError:
                pass
        elif year and not c_year:
            total -= 40

        if media_type:
            if c.get("type") == media_type:
                total += 120
            else:
                total -= 90

        total += quality_score(c) * 8
        return total

    scored = [(score(c), c) for c in candidates]
    scored = [(s, c) for s, c in scored if s > -10_000]
    if not scored:
        return {}

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]

    # Если нет ни года, ни типа, всё равно требуем достаточно хорошего названия.
    # Не возвращаем случайную карточку просто потому, что у неё больше данных.
    if not year and not media_type and _title_similarity(title, best) < 70:
        return {}

    return best


async def get_title_by_id(kp_id: str) -> dict:
    """Получение детальной информации о фильме"""
    url = f"{BASE_URL}/api/v2.2/films/{kp_id}"
    async with _client() as client:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            film = resp.json()
            genres = [
                g.get("genre")
                for g in film.get("genres", [])
                if isinstance(g, dict)
            ]
            countries = [
                c.get("country")
                for c in film.get("countries", [])
                if isinstance(c, dict)
            ]
            return {
                "id": str(film.get("kinopoiskId")),
                "kinopoiskId": str(film.get("kinopoiskId")),
                "imdbId": film.get("imdbId") or "",
                "title": film.get("nameRu") or film.get("nameOriginal") or "",
                "original_title": film.get("nameOriginal") or film.get("nameEn") or "",
                "description": film.get("description") or film.get("shortDescription") or "",
                "year": str(film.get("year", "")) if film.get("year") else "",
                "poster": film.get("posterUrl", ""),
                "cover": film.get("coverUrl", ""),
                "rating_kp": film.get("ratingKinopoisk"),
                "rating_imdb": film.get("ratingImdb"),
                "genres": genres,
                "countries": countries,
                "film_length": film.get("filmLength"),
                "type": _media_type(film.get("type")),
                "source": "kinopoisk",
            }
        except Exception as e:
            logger.error(f"[kinopoisk] Get title failed: {e}")
            return None


async def get_kp_trailers(kp_id: str) -> list:
    """Получение трейлеров"""
    url = f"{BASE_URL}/api/v2.2/films/{kp_id}/videos"
    async with _client() as client:
        try:
            resp = await client.get(url)
            if resp.status_code == 200:
                return [
                    {"url": i.get("url"), "name": i.get("name")}
                    for i in resp.json().get("items", [])
                    if i.get("site") == "YOUTUBE"
                ]
            return []
        except Exception:
            return []


async def get_kp_staff(kp_id: str) -> list:
    """Получение актеров и режиссеров"""
    url = f"{BASE_URL}/api/v1/staff"
    async with _client() as client:
        try:
            resp = await client.get(url, params={"filmId": kp_id})
            if resp.status_code == 200:
                return [
                    {
                        "nameRu": p.get("nameRu"),
                        "nameEn": p.get("nameEn"),
                        "poster": p.get("posterUrl"),
                        "profession": p.get("professionText"),
                    }
                    for p in resp.json()
                    if p.get("professionKey") in ("ACTOR", "DIRECTOR")
                ][:15]
            return []
        except Exception:
            return []


async def get_kp_similars(kp_id: str) -> list:
    """Получение похожих фильмов"""
    url = f"{BASE_URL}/api/v2.2/films/{kp_id}/similars"
    async with _client() as client:
        try:
            resp = await client.get(url)
            if resp.status_code == 200:
                return [
                    {
                        "filmId": f.get("filmId"),
                        "nameRu": f.get("nameRu"),
                        "poster": f.get("posterUrl"),
                    }
                    for f in resp.json().get("items", [])
                ][:6]
            return []
        except Exception:
            return []