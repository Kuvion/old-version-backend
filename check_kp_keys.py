import requests

keys = [
      "43297675-da54-48bd-832c-25bbc11417b8",
      "40eb35df-2632-47fb-8141-5de50f33d89d",
      "29d3087b-cc3e-423b-80af-3441c75930b3",
      "b824f221-8882-4925-8a78-58890fe7c6df",
      "5cab4c0a-fd13-4c4f-9355-97f593037324",
      "cfd2d9b3-e576-4f2b-8d5e-487662b5b55e",
      "ef451a64-5305-4999-9695-383c938629e3"
]

url = "https://kinopoiskapiunofficial.tech/api/v2.2/films/5494049"  # любой существующий ID

for i, key in enumerate(keys, 1):
    headers = {"X-API-KEY": key}
    try:
        resp = requests.get(url, headers=headers, timeout=10)
        print(f"{i}. Ключ {key[:8]}... -> Статус: {resp.status_code}")
        if resp.status_code == 200:
            print(f"   Остаток: {resp.headers.get('X-RateLimit-Remaining', 'нет заголовка')}")
            print(f"   Сброс: {resp.headers.get('X-RateLimit-Reset', 'нет заголовка')}")
        else:
            print(f"   Ошибка: {resp.text[:200]}")  # первые 200 символов ответа
    except Exception as e:
        print(f"{i}. Ошибка соединения: {e}")
    print("-" * 40)