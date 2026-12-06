"""
catalog_builder.py — движок наполнения catalog.db. Управляется из админки (/admin).
Использует ТОЛЬКО builder-ключи из api_keys.json — лимиты сайта не трогает.
Прогресс сохраняется: после лимита жми «Продолжить» — продолжится с места остановки.

Источники:
  top250_films / top100_popular / top250_series — топы Кинопоиска (API1)
  years        — фильмы по годам, по популярности (API1)
  premieres    — кинопремьеры по месяцам (API1)
  releases     — цифровые релизы по месяцам (API1)
  filter_v15   — произвольный фильтр poiskkino: тип + диапазон лет (API2)
  urls         — вставляешь ссылки вида kinopoisk.ru/film/12345/ или просто ID —
                 сборщик тянет полные карточки (с описанием) по каждому ID (API1)
"""
import asyncio
import json
import os
import re
import time
import logging
from collections import deque

import catalog_store
import kinopoisk_provider as kp

logger = logging.getLogger(__name__)

PROGRESS_PATH = os.getenv('BUILDER_PROGRESS', 'build_catalog_progress.json')
DELAY = float(os.getenv('BUILDER_DELAY', '1.2'))
# Для массовой загрузки ID: несколько запросов одновременно.
# Не ставь слишком большое значение — API может начать отвечать 429.
BUILDER_CONCURRENCY = max(1, int(os.getenv('BUILDER_CONCURRENCY', '8')))
BUILDER_BATCH_SIZE = max(BUILDER_CONCURRENCY, int(os.getenv('BUILDER_BATCH_SIZE', '100')))
BUILDER_MAX_IDS = max(1, int(os.getenv('BUILDER_MAX_IDS', '250000')))
BUILDER_RETRIES = max(0, int(os.getenv('BUILDER_RETRIES', '2')))
API1_PAGES_MAX = int(os.getenv('BUILDER_API1_PAGES', '5'))   # кап бесплатного тарифа API1
API2_STEPS_MAX = int(os.getenv('BUILDER_API2_STEPS', '10'))  # кап demo-тарифа API2

TOP_TYPES = {
    'top250_films': ('TOP_250_BEST_FILMS', 'Топ-250 лучших фильмов'),
    'top100_popular': ('TOP_100_POPULAR_FILMS', 'Топ-100 популярных фильмов'),
    'top250_series': ('TOP_250_BEST_TV_SHOWS', 'Топ-250 сериалов'),
}
FILTER_TYPES = {
    'movie': 'Фильмы', 'tv-series': 'Сериалы', 'anime': 'Аниме',
    'cartoon': 'Мультфильмы', 'animated-series': 'Мультсериалы',
}
SOURCES = list(TOP_TYPES) + ['years', 'premieres', 'releases', 'filter_v15', 'collection', 'urls', 'fix_missing_ids']

FIELDS_V15 = ['id', 'externalId', 'name', 'enName', 'alternativeName', 'names', 'description',
              'shortDescription', 'type', 'year', 'rating', 'votes', 'genres', 'countries',
              'poster', 'backdrop', 'isSeries']


class BuilderQuota(Exception):
    """Суточные лимиты builder-ключей исчерпаны."""


def parse_kp_ids(text: str) -> list[str]:
    """Достаёт ID Кинопоиска из сырого текста: ссылки /film/123/, /series/123/,
    голые числа через пробел/запятую/новую строку.
    ФИКС: дедупликация раньше шла через `tok not in ids` по СПИСКУ — это
    O(n²). На 150k ID сервер (весь event loop!) замерзал на минуты после
    нажатия «Запустить». Теперь дедуп через set: O(n), доли секунды."""
    text = (text or '').replace(',', '\n').replace(';', '\n')
    ids: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r'(?:film|series)/(\d{3,})', text):
        tok = m.group(1)
        if tok not in seen:
            seen.add(tok)
            ids.append(tok)
    for tok in re.findall(r'(?<![\w./-])(\d{3,8})(?![\w])', text):
        if tok not in seen:
            seen.add(tok)
            ids.append(tok)
    return ids[:BUILDER_MAX_IDS]


def _norm_list_movie(m: dict) -> dict:
    ext = m.get('externalId') or {}
    names = [x for x in dict.fromkeys([m.get('name'), m.get('enName'), m.get('alternativeName')]) if x]
    rating = m.get('rating')
    poster = m.get('poster')
    if isinstance(poster, dict):
        poster = poster.get('url') or ''
    return {
        'id': str(m.get('id')) if m.get('id') else '',
        'kinopoiskId': str(m.get('id')) if m.get('id') else '',
        'imdbId': str(ext.get('imdb') or ''),
        'tmdbId': str(ext.get('tmdb') or ''),
        'title': m.get('name') or m.get('enName') or '',
        'original_title': m.get('enName') or m.get('alternativeName') or '',
        'alternative_titles': names,
        'year': str(m.get('year') or ''),
        'type': '',
        'poster': poster or '',
        'cover': '',
        'description': '',
        'genres': [],
        'countries': [],
        'rating_kp': rating.get('kp') if isinstance(rating, dict) else rating,
        'rating_imdb': rating.get('imdb') if isinstance(rating, dict) else None,
        'rating_tmdb': rating.get('tmdb') if isinstance(rating, dict) else None,
        'source': 'kinopoisk',
    }


class CatalogBuilder:
    def __init__(self):
        self.state = 'idle'          # idle | running | paused | quota | error
        self.task = None
        self.source = ''
        self.params = {}
        self.label = ''
        self.progress = {}
        self.stats = {'pages_done': 0, 'items_added': 0, 'current': '—'}
        self.logs = deque(maxlen=300)
        self._stop = False
        # Фаза работы — для плитки «Что происходит» в админке
        self.phase = 'idle'
        self.phase_text = ''
        # Автопродолжение после исчерпания суточного лимита
        self.auto_resume = False
        self._quota_task = None
        # Кэш COUNT(*) каталога: status() дёргается каждые 2.5с
        self._titles_cache = (0.0, 0)
        self._load_progress()
        self._restore_session()

    # ---------- инфраструктура ----------
    def log(self, msg):
        self.logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        logger.info('[builder] %s', msg)

    def set_phase(self, key: str, text: str):
        """Текущий этап работы — видно в админке, что делает сборщик."""
        self.phase = key
        self.phase_text = str(text or '')

    def _titles_total(self) -> int:
        now = time.time()
        ts, val = self._titles_cache
        if now - ts > 30:
            try:
                val = catalog_store.catalog_count()
                self._titles_cache = (now, val)
            except Exception:
                pass
        return val or 0

    def _restore_session(self):
        """Поднимает последнюю сессию из прогресс-файла после перезапуска
        сервера: источник, параметры, очередь ID, состояние. Благодаря этому
        «Продолжить» работает и после рестарта, а автопродолжение
        подхватывается само (см. boot())."""
        s = self.progress.get('_session') or {}
        src = str(s.get('source') or '')
        if not src or src not in SOURCES:
            self.progress.pop('_session', None)
            return
        self.source = src
        self.params = dict(s.get('params') or {})
        self.label = str(s.get('label') or '')
        self.auto_resume = bool(s.get('auto_resume'))
        st = s.get('stats') or {}
        self.stats = {
            'pages_done': int(st.get('pages_done') or 0),
            'items_added': int(st.get('items_added') or 0),
            'current': str(st.get('current') or self.label or '—'),
        }
        if self.source == 'urls':
            q = self.progress.get('urls') or {}
            qids = [str(x) for x in (q.get('ids') or [])]
            if qids:
                qdone = {str(x) for x in (q.get('done') or [])}
                self.stats['queue_total'] = len(qids)
                self.stats['queue_left'] = sum(1 for i in qids if i not in qdone)
        saved_state = str(s.get('state') or '')
        # 'running' в файле = сервер прибило посреди прогона -> поднимаем как паузу
        if saved_state == 'quota':
            self.state = 'quota'
            self.set_phase('quota', 'Лимит был исчерпан — «Продолжить» или автопродолжение после сброса')
        elif saved_state in ('paused', 'running', 'error'):
            self.state = 'paused'
            self.set_phase('paused', 'Прогон прерван — нажми «Продолжить»')
        self.log(f'Сессия восстановлена из файла: {self.label or src} · состояние: {self.state}'
                 + (' · автопродолжение включено' if self.auto_resume else ''))

    def _load_progress(self):
        try:
            with open(PROGRESS_PATH, encoding='utf-8') as f:
                self.progress = (json.load(f) or {}).get('progress', {})
        except Exception:
            self.progress = {}


    def _session_snapshot(self):
        """Снимок сессии для прогресс-файла: по нему после рестарта
        сервера восстанавливаются источник/параметры/состояние."""
        params = dict(self.params or {})
        if self.source == 'urls':
            params.pop('ids', None)  # очередь и так хранится в progress['urls']['ids']
        return {
            'source': self.source,
            'params': params,
            'label': self.label,
            'state': self.state if self.state in ('running', 'paused', 'quota', 'error') else '',
            'stats': {k: self.stats.get(k) for k in
                      ('pages_done', 'items_added', 'current', 'queue_total', 'queue_left')},
            'auto_resume': bool(self.auto_resume),
            'saved_at': int(time.time()),
        }

    def _save_progress(self):
        try:
            if self.source and self.state in ('running', 'paused', 'quota', 'error'):
                self.progress['_session'] = self._session_snapshot()
            else:
                self.progress.pop('_session', None)
            tmp = PROGRESS_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'progress': self.progress, 'stats': self.stats}, f, ensure_ascii=False)
            os.replace(tmp, PROGRESS_PATH)
        except Exception:
            pass

    def _save_batch(self, raw, normalizer) -> int:
        items = []
        for x in raw or []:
            try:
                n = normalizer(x)
                if n and n.get('title'):
                    items.append(n)
            except Exception:
                continue
        try:
            self.set_phase('scan_db', f'Сверка с каталогом (скан БД): {len(items)} карточек')
            fresh = catalog_store.catalog_filter_new(items)
            self.set_phase('save_db', f'Запись в каталог: +{len(fresh)} карточек')
            catalog_store.catalog_upsert_sync(fresh)
            self.stats['items_added'] += len(fresh)
            return len(fresh)
        except Exception as exc:
            # Сбой сохранения одной пачки не должен ронять весь прогон.
            self.log(f'Ошибка сохранения пачки ({len(items)} карточек пропущено): {exc}')
            return 0

    async def _gate(self):
        while self.state == 'paused' and not self._stop:
            await asyncio.sleep(0.4)
        if self._stop:
            raise asyncio.CancelledError

    async def _fetch_api1(self, path: str, params: dict):
        resp, state = await kp._request('api1', 'GET', f'{kp.API1_BASE}{path}', pool='builder', params=params)
        if state in ('exhausted', 'unavailable'):
            raise BuilderQuota()
        return resp

    # ---------- управление ----------
    async def start(self, source: str, params: dict):
        if self.state in ('running', 'paused'):
            return False, 'Сборка уже идёт'
        if source not in SOURCES:
            return False, 'Неизвестный источник'

        needs_api1 = source in TOP_TYPES or source in ('years', 'premieres', 'releases', 'urls', 'fix_missing_ids')
        needs_api2 = source in ('collection', 'filter_v15')
        if needs_api1 and not kp.api_keys('api1', 'builder'):
            return False, 'В api_keys.json пусто в kinopoisk_unofficial.builder_keys'
        if needs_api2 and not kp.api_keys('api2', 'builder'):
            return False, 'В api_keys.json пусто в poiskkino.builder_keys'

        params = dict(params or {})
        auto_resume = bool(params.pop('auto_resume', False))
        reset_progress = bool(params.pop('reset_progress', False))
        self.set_phase('prep', 'Подготовка: разбор параметров')
        cur_year = time.localtime().tm_year

        if source == 'collection':
            slug = str(params.get('slug') or '').strip().strip('/')
            if not slug:
                return False, 'Укажи slug коллекции (например top250)'
            params = {'slug': slug}
        elif source == 'urls':
            raw = str(params.get('urls') or '')
            ids = parse_kp_ids(raw) if raw.strip() else []
            prog = self.progress.setdefault('urls', {'done': []})
            if reset_progress:
                prog['done'] = []
                prog['ids'] = []
                self.log('Прогресс очереди сброшен — начну список с начала')
            if not ids:
                saved = [str(x) for x in (prog.get('ids') or [])]
                if saved:
                    ids = saved
                    self.log(f'Поле списка пусто — подхватываю сохранённую очередь: {len(saved)} ID')
                else:
                    return False, ('Не найдено ни одного ID. Пример: kinopoisk.ru/film/263682/ '
                                   '(или оставь поле пустым — продолжится сохранённая очередь)')
            prog['ids'] = [str(x) for x in ids]
            params = {'ids': ids}
        elif source == 'filter_v15':
            typ = str(params.get('type') or 'movie').strip()
            if typ not in FILTER_TYPES:
                return False, 'Неизвестный тип'
            try:
                fy = int(params.get('from_year') or 1980)
                ty = int(params.get('to_year') or cur_year)
            except (TypeError, ValueError):
                return False, 'Годы должны быть числами'
            params = {'type': typ, 'from_year': min(fy, ty), 'to_year': max(fy, ty)}
        elif source == 'years':
            try:
                fy, ty = int(params.get('from_year') or 1980), int(params.get('to_year') or cur_year)
            except (TypeError, ValueError):
                return False, 'Годы должны быть числами'
            params = {'from_year': min(fy, ty), 'to_year': max(fy, ty)}
        elif source in ('premieres', 'releases'):
            try:
                fy = int(params.get('from_year') or cur_year)
                ty = int(params.get('to_year') or cur_year)
            except (TypeError, ValueError):
                return False, 'Годы должны быть числами'
            params = {'from_year': min(fy, ty), 'to_year': max(fy, ty)}

        labels = {
            'fix_missing_ids': lambda p: 'Дозаполнение kinopoisk_id',
            'years': lambda p: f"Годы {p['from_year']}–{p['to_year']}",
            'premieres': lambda p: f"Премьеры {p['from_year']}–{p['to_year']}",
            'releases': lambda p: f"Цифровые релизы {p['from_year']}–{p['to_year']}",
            'filter_v15': lambda p: f"{FILTER_TYPES[p['type']]} {p['from_year']}–{p['to_year']}",
            'collection': lambda p: f"Коллекция {p.get('slug')}",
            'urls': lambda p: f"Ссылки/ID ({len(p['ids'])})",
        }
        self.source, self.params = source, params
        self.auto_resume = auto_resume
        self.label = labels[source](params) if source in labels else TOP_TYPES[source][1]
        self._stop = False
        self.state = 'running'
        # «за прогон» — с нуля на каждый запуск
        self.stats = {'pages_done': 0, 'items_added': 0, 'current': self.label}
        self.log(f'Старт: {self.label}' + (' · автопродолжение включено' if auto_resume else ''))
        self.set_phase('prep', 'Запускаю прогон…')
        self.task = asyncio.create_task(self._run())
        return True, 'Запущено'

    def pause(self):
        if self.state != 'running':
            return False
        self.state = 'paused'
        self.log('Пауза')
        self.set_phase('paused', 'Пауза — нажми «Продолжить»')
        self._save_progress()
        return True

    def resume(self):
        if self.state == 'running':
            return False
        if self.state == 'idle' and not self.source:
            return False
        # После «Стоп» флаг _stop взведён — обязательно снимаем, иначе
        # новый прогон завершится мгновенно.
        self._stop = False
        self.state = 'running'
        self.log('Продолжаем')
        self.set_phase('resume', 'Продолжаю с сохранённого места…')
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())
        return True

    def stop(self):
        if self.state == 'idle':
            return False
        self._stop = True
        if self._quota_task is not None and not self._quota_task.done():
            self._quota_task.cancel()
            self._quota_task = None
        if self.task is None or self.task.done():
            self.state = 'idle'
        else:
            self.state = 'running'
        self.log('Остановлено администратором, прогресс сохранён')
        self.set_phase('idle', '')
        self._save_progress()
        return True

    def set_auto_resume(self, enabled: bool):
        """Чекбокс в админке: продолжать прогон самому, когда суточный
        лимит builder-ключей сбросится."""
        self.auto_resume = bool(enabled)
        if self.auto_resume and self.state == 'quota':
            self._ensure_quota_waiter()
        elif not self.auto_resume and self._quota_task is not None:
            if not self._quota_task.done():
                self._quota_task.cancel()
            self._quota_task = None
        self.log('Автопродолжение ' + ('включено' if self.auto_resume else 'выключено'))
        self._save_progress()
        return True

    def boot(self):
        """Вызывается из main.py при старте сервера: если прошлая сессия
        остановилась на исчерпании лимита и автопродолжение включено —
        поднимаем фоновое ожидание сброса."""
        try:
            if self.state == 'quota' and self.auto_resume:
                self.log('Автопродолжение активно: жду сброса лимита')
                self._ensure_quota_waiter()
        except Exception as exc:
            logger.warning('[builder] boot: %s', exc)

    def _ensure_quota_waiter(self):
        if self._quota_task is None or self._quota_task.done():
            self._quota_task = asyncio.create_task(self._quota_waiter())

    async def _quota_waiter(self):
        """Фоновое ожидание сброса суточного лимита. Счётчики в
        kinopoisk_provider сбрасываются сами при смене суток ПО UTC
        (_today() = time.gmtime), поэтому достаточно раз в 5 минут
        проверять pool_exhausted: пул доступен — продолжаем прогон сами."""
        try:
            while not self._stop and self.auto_resume:
                if self.state != 'quota':
                    return
                api = 'api2' if self.source in ('collection', 'filter_v15') else 'api1'
                try:
                    exhausted = kp.pool_exhausted(api, 'builder')
                except Exception:
                    exhausted = True
                if not exhausted:
                    self.log('Автопродолжение: лимит сброшен — продолжаю прогон')
                    self.resume()
                    return
                eta = self._next_quota_reset_ts()
                eta_str = time.strftime('%H:%M', time.localtime(eta))
                self.set_phase('quota', f'Лимит исчерпан — автопродолжение ~в {eta_str} '
                                        f'(проверка каждые 5 минут)')
                await asyncio.sleep(300)
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _next_quota_reset_ts() -> float:
        """Следующая полночь по UTC — в этот момент в kinopoisk_provider
        сутки счётчиков меняются и лимиты обнуляются автоматически."""
        now = time.time()
        tm = time.gmtime(now)
        secs_today = tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec
        return now - secs_today + 86400

    def status(self):
        return {
            'state': self.state,
            'label': self.label or '—',
            'current': self.stats.get('current', '—'),
            'pages_done': self.stats.get('pages_done', 0),
            'items_added': self.stats.get('items_added', 0),
            'phase': self.phase,
            'phase_text': self.phase_text,
            'queue_total': self.stats.get('queue_total'),
            'queue_left': self.stats.get('queue_left'),
            'auto_resume': bool(self.auto_resume),
            'titles_total': self._titles_total(),
            'logs': list(self.logs)[-80:],
            'builder_keys': {'api1': len(kp.api_keys('api1', 'builder')),
                             'api2': len(kp.api_keys('api2', 'builder'))},
        }

    # ---------- рабочий цикл ----------
    async def _run(self):
        try:
            if self.source in TOP_TYPES:
                prog = self.progress.setdefault('top:' + TOP_TYPES[self.source][0], {'pages': []})
                await self._run_top(TOP_TYPES[self.source][0], prog)
            elif self.source == 'years':
                for year in range(int(self.params['to_year']), int(self.params['from_year']) - 1, -1):
                    if self._stop:
                        break
                    await self._run_year(year, self.progress.setdefault(f'year:{year}', {'pages': []}))
            elif self.source in ('premieres', 'releases'):
                await self._run_months(self.source)
            elif self.source == 'filter_v15':
                await self._run_filter_v15(self.params['type'],
                                           int(self.params['from_year']), int(self.params['to_year']))
            elif self.source == 'collection':
                await self._run_collection(str(self.params.get('slug')))
            elif self.source == 'urls':
                ids = [str(x) for x in (self.params.get('ids') or [])]
                if not ids:
                    ids = [str(x) for x in ((self.progress.get('urls') or {}).get('ids') or [])]
                await self._run_urls(ids)
            elif self.source == 'fix_missing_ids':
                await self._run_fix_missing_ids()
            self.state = 'idle'
            self.set_phase('idle', '')
            if not self._stop:
                self.log(f'Готово ✔ добавлено за прогон: {self.stats["items_added"]}, всего в БД: {catalog_store.catalog_count()}')
        except BuilderQuota:
            self.state = 'quota'
            if self.auto_resume:
                self.set_phase('quota', 'Суточный лимит исчерпан — автопродолжение после сброса включено')
                self.log('Суточный лимит builder-ключей исчерпан. Прогресс и очередь сохранены — '
                         'автопродолжение продолжит прогон после сброса лимита.')
                self._ensure_quota_waiter()
            else:
                self.set_phase('quota', 'Суточный лимит исчерпан — завтра нажми «Продолжить»')
                self.log('Суточный лимит builder-ключей исчерпан. Прогресс и очередь сохранены — '
                         'завтра нажми «Продолжить» (список вставлять не нужно).')
        except asyncio.CancelledError:
            self.state = 'idle'
            self.set_phase('idle', '')
        except Exception as exc:
            self.state = 'error'
            self.set_phase('error', f'Ошибка: {str(exc)[:200]}')
            self.log(f'Ошибка: {exc}')
            logger.exception('[builder] crash')
        finally:
            self._save_progress()

    async def _run_top(self, top_type: str, prog: dict):
        done = set(prog.get('pages') or [])
        for page in range(1, API1_PAGES_MAX + 1):
            if page in done:
                continue
            await self._gate()
            resp = await self._fetch_api1('/api/v2.2/films/top', {'type': top_type, 'page': page})
            if resp is None or resp.status_code != 200:
                self.log(f'{self.label}: стр.{page} недоступна ({getattr(resp, "status_code", "сеть")}), пропуск')
            else:
                films = resp.json().get('items') or []
                added = self._save_batch(films, kp._normalize_api1)
                self.log(f'{self.label}: стр.{page}: +{added}/{len(films)} (в БД: {catalog_store.catalog_count()})')
                if len(films) < 20:
                    done.add(page)
                    prog['pages'] = sorted(done)
                    break
            done.add(page)
            prog['pages'] = sorted(done)
            self.stats['pages_done'] += 1
            self.stats['current'] = f'{self.label}, стр.{page}'
            self._save_progress()
            await asyncio.sleep(DELAY)

    async def _run_year(self, year: int, prog: dict):
        done = set(prog.get('pages') or [])
        for page in range(1, API1_PAGES_MAX + 1):
            if page in done:
                continue
            await self._gate()
            resp = await self._fetch_api1('/api/v2.2/films', {
                'order': 'NUM_VOTE', 'yearFrom': year, 'yearTo': year, 'page': page})
            if resp is None or resp.status_code != 200:
                # Сбой сети/5xx: выходим БЕЗ пометки года выполненным —
                # следующий прогон повторит его (готовые страницы в
                # прогрессе сохранены и будут пропущены).
                self.log(f'{year}: стр.{page} недоступна '
                         f'({getattr(resp, "status_code", "сеть")}), год оставляю незавершённым')
                return
            films = resp.json().get('items') or []
            added = self._save_batch(films, kp._normalize_api1)
            done.add(page)
            prog['pages'] = sorted(done)
            self.stats['pages_done'] += 1
            self.stats['current'] = f'{year}, стр.{page}'
            self.log(f'{year}: стр.{page}: +{added}/{len(films)} (в БД: {catalog_store.catalog_count()})')
            self._save_progress()
            if len(films) < 20:
                break
            await asyncio.sleep(DELAY)
        prog['done'] = True

    async def _run_months(self, kind: str):
        """kind: 'premieres' (/api/v2.2/films/premieres) или 'releases' (/api/v2.1/films/releases)."""
        path = '/api/v2.2/films/premieres' if kind == 'premieres' else '/api/v2.1/films/releases'
        for year in range(int(self.params['to_year']), int(self.params['from_year']) - 1, -1):
            for month in range(12, 0, -1):
                key = f'{kind}:{year}-{month}'
                prog = self.progress.setdefault(key, {'done': False})
                if prog.get('done'):
                    continue
                await self._gate()
                resp = await self._fetch_api1(path, {'year': year, 'month': month})
                if resp is None or resp.status_code != 200:
                    # Временная недоступность (сеть/5xx): НЕ помечаем месяц
                    # сделанным — иначе он навсегда выпадет из выборки.
                    self.log(f'{self.label}: {year}-{month:02d} недоступно '
                             f'({getattr(resp, "status_code", "сеть")}), повторим в следующем прогоне')
                    self.stats['current'] = f'{self.label}, {year}-{month:02d} (пропуск)'
                    await asyncio.sleep(DELAY)
                    continue
                data = resp.json()
                items = data.get('films') or data.get('items') or data.get('releases') or []
                added = self._save_batch(items, kp._normalize_api1)
                self.log(f'{self.label}: {year}-{month:02d}: +{added}/{len(items)} (в БД: {catalog_store.catalog_count()})')
                prog['done'] = True
                self.stats['pages_done'] += 1
                self.stats['current'] = f'{self.label}, {year}-{month:02d}'
                self._save_progress()
                await asyncio.sleep(DELAY)

    async def _run_filter_v15(self, typ: str, fy: int, ty: int):
        for year in range(ty, fy - 1, -1):
            prog = self.progress.setdefault(f'f15:{typ}:{year}', {'cursor': None, 'steps': 0})
            for step in range(int(prog.get('steps') or 0), API2_STEPS_MAX):
                await self._gate()
                q = [('year', str(year)), ('type', typ), ('notNullFields', 'name'),
                     ('sortField', 'votes.kp'), ('sortType', '-1'), ('limit', '10')]
                q += [('selectFields', f) for f in FIELDS_V15]
                if prog.get('cursor'):
                    q.append(('next', prog['cursor']))
                resp, state = await kp._request('api2', 'GET', f'{kp.API2_BASE}/v1.5/movie',
                                                pool='builder', params=q)
                if state in ('exhausted', 'unavailable'):
                    raise BuilderQuota()
                if resp is None or resp.status_code != 200:
                    self.log(f'{FILTER_TYPES[typ]} {year}: шаг {step + 1} недоступен '
                             f'({getattr(resp, "status_code", "сеть")})')
                    break
                data = resp.json()
                docs = data.get('docs') or []
                added = self._save_batch(docs, kp._normalize_api2)
                prog['steps'] = step + 1
                prog['cursor'] = data.get('next')
                self.stats['pages_done'] += 1
                self.stats['current'] = f'{FILTER_TYPES[typ]} {year}, шаг {step + 1}'
                self.log(f'{FILTER_TYPES[typ]} {year}: шаг {step + 1}: +{added}/{len(docs)} '
                         f'(в БД: {catalog_store.catalog_count()})')
                self._save_progress()
                if not data.get('hasNext') or not docs:
                    break
                await asyncio.sleep(DELAY)

    async def _run_collection(self, slug: str):
        prog = self.progress.setdefault(f'col:{slug}', {'cursor': None, 'steps': 0})
        for step in range(int(prog.get('steps') or 0), API2_STEPS_MAX):
            await self._gate()
            q = [('limit', '10')] + [('selectFields', f) for f in FIELDS_V15]
            if prog.get('cursor'):
                q.append(('next', prog['cursor']))
            resp, state = await kp._request('api2', 'GET', f'{kp.API2_BASE}/v1.5/list/{slug}',
                                            pool='builder', params=q)
            if state in ('exhausted', 'unavailable'):
                raise BuilderQuota()
            if resp is None or resp.status_code != 200:
                self.log(f'Коллекция {slug}: шаг {step + 1} недоступен ({getattr(resp, "status_code", "сеть")})')
                break
            data = resp.json()
            movies = data.get('movies') or {}
            docs = movies.get('docs') or []
            added = self._save_batch(docs, _norm_list_movie)
            prog['steps'] = step + 1
            prog['cursor'] = movies.get('next')
            self.stats['pages_done'] += 1
            self.stats['current'] = f'Коллекция {slug}, шаг {step + 1}'
            self.log(f'Коллекция {slug}: шаг {step + 1}: +{added}/{len(docs)} (в БД: {catalog_store.catalog_count()})')
            self._save_progress()
            if not movies.get('next') or not docs:
                break
            await asyncio.sleep(DELAY)

    async def _fetch_url_id(self, kid: str, semaphore: asyncio.Semaphore | None = None):
        """Загрузить одну карточку. Запросы выполняются параллельно.

        Важно: запись в SQLite здесь НЕ выполняется. Сначала собираем ответы,
        а затем сохраняем их последовательно в _run_urls — это не создаёт
        гонок между несколькими async-задачами при записи каталога.
        """
        for attempt in range(BUILDER_RETRIES + 1):
            await self._gate()
            try:
                if semaphore is None:
                    resp, state = await kp._request(
                        'api1', 'GET',
                        f'{kp.API1_BASE}/api/v2.2/films/{kid}',
                        pool='builder'
                    )
                else:
                    async with semaphore:
                        resp, state = await kp._request(
                            'api1', 'GET',
                            f'{kp.API1_BASE}/api/v2.2/films/{kid}',
                            pool='builder'
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt < BUILDER_RETRIES:
                    await asyncio.sleep(min(2 ** attempt, 5))
                    continue
                return kid, None, f'ошибка запроса: {exc}', False

            if state in ('exhausted', 'unavailable'):
                raise BuilderQuota()

            status = getattr(resp, 'status_code', None)
            # 429/5xx — временные ошибки, пробуем ещё раз.
            if status in (429, 500, 502, 503, 504) and attempt < BUILDER_RETRIES:
                await asyncio.sleep(min(2 ** attempt, 5))
                continue

            if status == 200 and resp is not None:
                try:
                    item = kp._normalize_api1(resp.json())
                    if item and item.get('title'):
                        return kid, item, None, True
                    return kid, None, 'пустая/неполная карточка', False
                except Exception as exc:
                    return kid, None, f'ошибка разбора ответа: {exc}', False

            # 404 и прочие окончательные ответы не держим в очереди бесконечно.
            return kid, None, f'недоступен ({status or "сеть"})', False

        return kid, None, 'не удалось получить карточку', False

    async def _run_urls(self, ids: list[str]):
        """Массовая загрузка карточек по ID. Очередь хранится в
        progress['urls']['ids'], обработанные ID — в ['done']: после
        лимита/рестарта сервера достаточно нажать «Продолжить» (или включить
        автопродолжение) — список ID заново вставлять не нужно.
        Тяжёлые операции с БД вынесены в поток, чтобы сайт не
        подзамораживался на записи пачек."""
        prog = self.progress.setdefault('urls', {'done': []})
        ids = [str(kid) for kid in (ids or [])] or [str(x) for x in (prog.get('ids') or [])]
        if ids:
            prog['ids'] = ids
        done = set(str(x) for x in (prog.get('done') or []))
        pending = [kid for kid in ids if kid not in done]

        # Экономия квоты: ID, уже существующие в каталоге, при сохранении
        # всё равно отбрасываются — не тратим на них запросы к API.
        try:
            already = catalog_store.catalog_existing_kp_ids(pending)
        except Exception:
            already = set()
        if already:
            pending = [kid for kid in pending if kid not in already]
            done |= already
            prog['done'] = sorted(done)
            self._save_progress()
            self.log(f'Пропускаю {len(already)} ID, которые уже есть в каталоге — квота на них не тратится')

        total = len(ids)
        self.stats['queue_total'] = total
        self.stats['queue_left'] = len(pending)
        self.set_phase('queue', f'Очередь: {total} ID · обработано ранее {total - len(pending)} · осталось {len(pending)}')
        self.log(
            f'Массовая загрузка: всего {total} ID, осталось {len(pending)}, '
            f'параллельно запросов: {BUILDER_CONCURRENCY}'
        )

        processed = 0
        batches = (len(pending) + BUILDER_BATCH_SIZE - 1) // BUILDER_BATCH_SIZE
        semaphore = asyncio.Semaphore(BUILDER_CONCURRENCY)
        for offset in range(0, len(pending), BUILDER_BATCH_SIZE):
            await self._gate()
            if self._stop:
                break

            batch = pending[offset:offset + BUILDER_BATCH_SIZE]
            bno = offset // BUILDER_BATCH_SIZE + 1
            self.set_phase('fetch', f'Пачка {bno}/{batches}: запрашиваю {len(batch)} карточек '
                                    f'у Кинопоиска ({BUILDER_CONCURRENCY} параллельно)')
            tasks = [asyncio.create_task(self._fetch_url_id(kid, semaphore)) for kid in batch]

            try:
                results = await asyncio.gather(*tasks)
            except BuilderQuota:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            except asyncio.CancelledError:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            new_items = []
            successful = 0

            for kid, item, error, ok in results:
                processed += 1
                self.stats['pages_done'] += 1
                self.stats['current'] = f'Обработка ID {kid}'
                if ok and item:
                    new_items.append((kid, item))
                    successful += 1
                else:
                    err = str(error or '')
                    if '429' in err or 'сеть' in err:
                        # 429 = лимит, «сеть» = временный сетевой сбой: ID НЕ
                        # помечаем выполненным — вернёмся к нему позже.
                        self.log(f'ID {kid}: {err} — оставляю в очереди')
                        continue
                    # 404/невалидный ответ: считаем обработанным, чтобы плохой
                    # ID не блокировал прогон навсегда.
                    done.add(kid)
                    if error:
                        self.log(f'ID {kid}: {error}')

            saved = True
            if new_items:
                self.set_phase('scan_db', f'Пачка {bno}: сверка с каталогом ({len(new_items)} карточек)')
                try:
                    items = [it for _, it in new_items]
                    fresh = await asyncio.to_thread(catalog_store.catalog_filter_new, items)
                    self.set_phase('save_db', f'Пачка {bno}: запись в каталог ({len(fresh)} карточек)')
                    added_rows = await asyncio.to_thread(catalog_store.catalog_upsert_sync, fresh)
                    if not isinstance(added_rows, int):
                        added_rows = len(fresh)  # старый catalog_store без счётчика вставок
                    self.stats['items_added'] += added_rows
                    self.stats['enriched'] = self.stats.get('enriched', 0) + max(0, len(fresh) - added_rows)
                except Exception as exc:
                    # Сбой сохранения не роняет прогон и НЕ помечает ID
                    # выполненными — пачка пере-fetch'ится при следующем запуске.
                    saved = False
                    self.log(f'Пачка {bno}: ошибка сохранения '
                             f'({len(new_items)} карточек, повторим позже): {exc}')
            if saved:
                for kid, _ in new_items:
                    done.add(kid)

            prog['done'] = sorted(done)
            self.stats['queue_left'] = sum(1 for k in pending if k not in done)
            self._save_progress()

            self.log(
                f'Пачка {bno}/{batches}: {len(batch)} ID, успешно получено {successful}, '
                f'осталось {self.stats["queue_left"]}, '
                f'новых строк {self.stats["items_added"]}, дополнено {self.stats.get("enriched", 0)}, '
                f'в БД {self._titles_total()}'
            )

            if DELAY > 0:
                await asyncio.sleep(DELAY)

            if self._stop:
                break

        self.log(
            f'Массовая загрузка завершена: обработано в этом запуске {processed}, '
            f'всего завершённых ID {len(done)} из {total}'
        )

    async def _run_fix_missing_ids(self):
        """Дозаполнение kinopoisk_id для записей-заглушек: ищем каждую по
        названию (builder-пул) и пристраиваем id; при коллизии с другой
        записью catalog_backfill_kp_id_sync сам сольёт дубликат."""
        prog = self.progress.setdefault('fixids',
                                        {'after_id': '', 'checked': 0, 'fixed': 0, 'merged': 0})
        after_id = str(prog.get('after_id') or '')
        while True:
            await self._gate()
            if self._stop:
                break
            stubs = catalog_store.catalog_get_missing_kp_ids_sync(50, after_id)
            if not stubs:
                self.log('Дозаполнение: записей без kinopoisk_id больше нет — проход завершён')
                prog['after_id'] = ''
                self._save_progress()
                break
            for stub in stubs:
                await self._gate()
                if self._stop:
                    break
                after_id = stub['canonical_id']
                title = str(stub.get('title') or '')
                if not title:
                    prog['checked'] = int(prog.get('checked') or 0) + 1
                    continue
                self.set_phase('fetch', f'Ищу по названию: {title}')
                match = await kp.provider.resolve_by_title(
                    title, str(stub.get('year') or ''), str(stub.get('type') or ''), pool='builder')
                if match is None:
                    if kp.pool_exhausted('api1', 'builder'):
                        raise BuilderQuota()
                    prog['checked'] = int(prog.get('checked') or 0) + 1
                    self._save_progress()
                    await asyncio.sleep(DELAY)
                    continue
                status = await asyncio.to_thread(
                    catalog_store.catalog_backfill_kp_id_sync, stub['canonical_id'], match)
                prog['checked'] = int(prog.get('checked') or 0) + 1
                if status == 'updated':
                    prog['fixed'] = int(prog.get('fixed') or 0) + 1
                elif status == 'merged_into_existing':
                    prog['merged'] = int(prog.get('merged') or 0) + 1
                self.stats['pages_done'] += 1
                self.stats['current'] = f'Дозаполнение: {title}'
                self._save_progress()
                await asyncio.sleep(DELAY)
            prog['after_id'] = after_id
            self.log(f"Дозаполнение: проверено {prog['checked']}, проставлено id {prog['fixed']}, "
                     f"слито с дублями {prog['merged']}")
            self._save_progress()


builder = CatalogBuilder()