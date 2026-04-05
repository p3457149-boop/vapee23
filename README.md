# TrustCheck Premium Bot

Однофайловый Telegram-бот под GitHub + Render.

## Что уже есть
- скрытая админка только для ADMIN_ID
- админу проверки бесплатные
- другим пользователям цена 499 ₽
- подробный отчёт по анкете
- решение: Одобрено / Ручная проверка / Не одобрено
- балл из 100, вероятность одобрения, индекс риска
- экран анализа 9–14 секунд
- тестовый режим оплаты до подключения YooKassa

## Быстрый деплой
1. Залей все файлы из этой папки в корень GitHub-репозитория.
2. На Render создай Web Service из репозитория.
3. Build Command:
   `pip install -r requirements.txt`
4. Start Command:
   `uvicorn main:app --host 0.0.0.0 --port $PORT`
5. Добавь переменные окружения из `env_example.txt`.
6. После первого деплоя вставь реальный адрес Render в `BASE_URL` и сделай redeploy.
7. Открой `/health`.
8. Потом напиши боту `/start`.

## Команды админа
- `/admin`
- `/set price 499`
- `/set approval 72`
- `/set manual 48`
- `/set analysis_min 9`
- `/set analysis_max 14`
- `/set app_name TrustCheck Premium`
