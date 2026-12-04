#!/usr/bin/env python3
"""
Разовая постройка триграммного индекса для поиска с опечатками.

Запустить ОДИН РАЗ после деплоя обновлённого catalog_store.py на уже
существующую БД (например, с 1 430 740 тайтлами):

    python3 rebuild_trigrams.py

Можно гонять и на живом сервере — читает/пишет обычными транзакциями,
без блокировки таблицы целиком (коммитит батчами по batch_size записей),
но на 1.4+ млн записей займёт какое-то время (порядок — минуты, зависит
от диска/CPU). Пока индекс не построен, поиск автоматически работает по
старой схеме (полный LIKE-скан) — сайт не сломается, просто опечатки не
будут распознаваться до завершения этого скрипта.

Использует CATALOG_DB_PATH из окружения (тот же, что и сам сервер).
"""
import sys
import time

from catalog_store import catalog_rebuild_trigrams_sync, CATALOG_DB_PATH


def main():
    print(f'[rebuild_trigrams] catalog: {CATALOG_DB_PATH}')
    t0 = time.time()
    stats = catalog_rebuild_trigrams_sync(batch_size=3000, progress=True)
    dt = time.time() - t0
    print(f"[rebuild_trigrams] готово: {stats['indexed']}/{stats['total']} записей за {dt:.1f}с")


if __name__ == '__main__':
    sys.exit(main())