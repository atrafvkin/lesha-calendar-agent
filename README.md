# календарь лёши

личный telegram-бот для одного подтверждённого владельца. этап 1: меню, серверный google oauth, реестр календарей и постоянные настройки в postgresql.

этап 2: реализованы разбор одиночного текста через настоящий gpt, сохранённые заявки/уточнения, проверка занятости и устойчивая запись google. результаты исходной живой приёмки: [отчёт этапа 2](docs/stage-02-report.md). режим записи задаётся явно; сводки, уведомления и приглашения выключены. исходная приёмка: [этап 1](docs/stage-01-report.md).

этап 3: еженедельные серии с одним родительским событием, фиксированным поясом, count/until и проверкой первых 90 местных календарных дней. бессрочность не ограничивается окном проверки. [план](docs/stage-03-plan.md), [фактическая приёмка и режим](docs/stage-03-report.md).

этап 4a: обычные и пересланные telegram voice создают одиночные встречи и недельные серии, голосом можно уточнять текущую заявку. расшифровка сохраняется перед разбором и открывается в той же карточке. модели: `gpt-transcribe` для речи и прежняя `gpt-6-luna` для встречи. лимиты: 5 минут включительно, 20 mb, 4000 символов. [план](docs/stage-04a-plan.md), [живая приёмка, расход и выпуск](docs/stage-04a-report.md). изображения добавлены в этапе 4b ниже; pdf и ссылки остаются следующими подэтапами.

## ресурсы

- [telegram-бот](https://t.me/lesha_calendar_agent_bot)
- [приложение](https://lesha-calendar-agent-production.up.railway.app/)

- [приватный репозиторий](https://github.com/atrafvkin/lesha-calendar-agent)
- [railway](https://railway.com/project/046e96d1-5f6d-4bee-b6e1-da8b72eb55ee)
- [https /health](https://lesha-calendar-agent-production.up.railway.app/health)
- [https /ready](https://lesha-calendar-agent-production.up.railway.app/ready)
- [google cloud](https://console.cloud.google.com/apis/dashboard?project=charming-mile-515312-u7)

## локальная проверка

python 3.12, uv 0.11.4. все версии и хеши пакетов закреплены в `uv.lock`. глобальные npm-пакеты не нужны.

```sh
uv sync --frozen
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

без `TEST_DATABASE_URL` интеграционные тесты честно пропускаются. в github actions запускается отдельный postgres 18, интеграционные тесты, повторная миграция, сравнение схемы и сборка docker. тесты создают уникальные временные схемы только в явно переданной тестовой базе.

```sh
export TEST_DATABASE_URL='postgresql://postgres:test-only@localhost:5432/calendar_test'
uv run pytest -q
uv run python scripts/check_migrations.py
```

## запуск

переменные из [описания окружения](docs/environment.md) задаются в локальном `.env` или railway variables. `.env` и `.secrets/` не отслеживаются. не копировать production webhook на другой бот и не запускать локальную копию с production токеном.

```sh
uv run alembic upgrade head
uv run python -m app
```

http слушает `0.0.0.0:$PORT`. production запускается из docker. локальный компьютер не участвует в обработке.

## деплой

проверенный commit ветки `codex/stage-04a-voice` приватного репозитория подключён к отдельному railway-сервису. конфигурация через railway service api (снимок `deploy/railway-service.json`) задаёт dockerfile, pre-deploy `timeout 120 alembic upgrade head`, `/ready` и постоянный перезапуск. дополнительный лимит railway pre-deploy: 150 секунд. ошибка миграции прерывает выпуск.

порядок: postgres и volume, переменные, домен, точный redirect google, bot token, деплой, согласие google из кнопки telegram. каждый старт повторяет регистрацию webhook своего бота. имя и команды предварительно сравниваются с telegram и меняются только при отличии; их rate limit не блокирует webhook. polling отсутствует. без bot token работает только http-основа, webhook отвечает 503 с правильным секретом: это не считается готовым telegram-ботом.

## живая проверка подключения

в railway console основного app service:

```sh
/app/.venv/bin/python -m app.verify_connection
```

команда принудительно обновляет access token, читает calendar list и проверяет сохранённые настройки. событий не читает и не изменяет. выводит только счётчики, технический статус и hash настроек, без токенов и календарных названий. для сравнения после restart/redeploy повторить с `--expect-preferences` и hash из первого запуска; несовпадение завершает проверку с ошибкой.

## дальнейшая работа

контроль gpt после добавления `OPENAI_API_KEY` в основной railway-сервис:

```sh
/app/.venv/bin/python -m app.probe_parser
```

команда выполняет три настоящих синтетических запроса без чтения персональных событий и без записи google. выводит структурированные результаты и фактический usage. ошибка/отсутствие ключа не считается успешным подключением.

- [требования](docs/product-spec.md)
- [архитектура](docs/architecture.md)
- [решения](docs/decisions.md)
- [план этапов](docs/roadmap.md)
- [отчёт этапа 1](docs/stage-01-report.md)

изображения (этап 4b): `IMAGE_ENABLED=true` включает photo, jpeg/png/webp documents и альбомы до 5 изображений. `gpt-6-luna` читает изображения напрямую, caption помогает выбрать календарь. «завтра» внутри скриншота требует видимой исходной даты или уточнения полной даты. архитектура и лимиты: `docs/stage-04b-plan.md`; фактический выпуск: `docs/stage-04b-report.md`. pdf/heic/анимации/ссылки пока не поддерживаются.

## завершение рабочего режима

актуальная работа: [план частей a–e](docs/final-delivery-plan.md), [фактический production-отчёт](docs/final-production-report.md). частьa добавляет расписание07:00 и одно редактируемое сообщение с тремя разделами. состояние доставки и очередь хранятся в postgres. feature flags `SCHEDULE_ENABLED` и `CALENDAR_SYNC_ENABLED` по умолчаниюfalse; фактическое включение подтверждается только отчётом. pdf/url будут включаться отдельными проверенными выпусками.

частьb: отдельный `CHANGE_NOTIFICATIONS_ENABLED` запускает уведомления только для календарей, где владелец включил «сообщать об изменениях». код использует incremental polling с полным тихим восстановлением при истечении токена, без google watch. включение в production и результаты приёмки фиксируются в итоговом отчёте.
