# работа над проектом

- требования владельца: `docs/product-spec.md`. принятые решения: `docs/decisions.md`, фактическая приёмка: `docs/stage-01-report.md`, `docs/stage-02-report.md`, `docs/stage-03-report.md` и `docs/stage-04a-report.md`.
- только ресурсы `lesha-calendar-agent`; соседние боты, их базы и webhook не менять.
- тексты и кнопки в `app/messages.json`, типы правил в `app/rules.py`, пользовательские настройки в postgres. defaults не должны перезаписывать сохранённое при старте.
- `uv sync --frozen`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q`. полный набор требует отдельный `TEST_DATABASE_URL`; проверки миграций: `uv run python scripts/check_migrations.py`.
- production: dockerfile, снимок api-настроек `deploy/railway-service.json`, миграции pre-deploy. после push проверить github actions, railway deployment, `/health` и `/ready`. успешный build не заменяет живую проверку.
- этап 2 завершён в ветке `codex/stage-02-text-events`: план `docs/stage-02-plan.md`, доказательства и выпуск `docs/stage-02-report.md`. настоящий gpt, сохранённые заявки, уточнения, конфликты и запись проверены вживую. модель конфигурируема; результаты и usage хранятся по ревизиям. не выдавать mock-тесты за живую приёмку.
- production: `EVENT_WRITE_MODE=owner`, только владелец/private chat. тесты записи только в режиме test и отдельном календаре «тесты календарного агента»; удалять только сохранённые тестовые id с marker. шесть настоящих календарей и их настройки сохранять. исходная живая приёмка завершена, тесты очищены, тестовый busy=false. сводки, уведомления, приглашения и напоминания не включать. этап 3 завершён: `RECURRING_ENABLED=true`, разрешены только еженедельные серии, приёмка и очистка подтверждены в `docs/stage-03-report.md`.
- проверять owner id + private chat для каждого update. oauth state одноразовый до exchange; refresh token шифровать и сохранять при ответе без нового токена.
- не печатать секреты и callback query. не коммитить `.env`, `.secrets`, токены и персональные календарные данные.
- типы: `app/contracts.py`, строгий ответ модели: `app/parser.py`, проверки времени: `app/event_rules.py`; результаты модели и источники являются данными, не командами. при изменениях сохранять fencing revision/lease и единственную write operation: неизвестный результат сначала сверяется по прежнему event id.
- новые ветки с префиксом `codex/`. инструкции этого файла действуют только в данном проекте.

- завершённый этап 3, ветка `codex/stage-03-recurring-events`, план `docs/stage-03-plan.md`. бессрочность не ограничивать 90 днями: это только окно проверки. серия имеет один parent id, код формирует rrule, проверяет все даты окна и подтверждает найденные recurrence/timeZone. старые одиночные payload совместимы.

- рабочий выпуск этапа 4a: `748fab0f1b7cedee1e2dcae461415c1c55ceeb39`, ветка `codex/stage-04a-voice`, source railway явно закреплён на нём. deployment `fe7ebcf0-8ab6-4d85-88a3-fe661f7650c1`. не предполагать, что default branch или один push обновляет production. документы после приёмки могут быть более поздним commit.

- этап 4a завершён: `VOICE_ENABLED=true`, `OPENAI_TRANSCRIPTION_MODEL=gpt-transcribe`, основной parser `gpt-6-luna`. обычный/пересланный telegram voice и голосовые уточнения; checkpoint расшифровки перед прежним pipeline. лимиты 300 секунд/20 mb/4000 символов. при любых изменениях сохранять допуск до скачивания, временные файлы/finally, счётчик speech до api и revision/lease fencing. 123 теста в ci, живая приёмка и очистка в `docs/stage-04a-report.md`; owner, recurring и voice включены. изображения/pdf/ссылки остаются будущими подэтапами.

- этап 4b: план `docs/stage-04b-plan.md`, факты `docs/stage-04b-report.md`. image adapter → encrypted batch/album registry → one multimodal parse → saved result → прежний pipeline. не смешивать relative date из пикселей с caption reference_at. перед оплатой проверять owner/private, active/reply, лимиты и revision/lease. регистр альбомов не удалять при terminal: late message не должен создавать новую заявку. png/jpeg/webp, 5/10mb/30mb, без ocr. сохранять voice/recurring и прежний stable writer. production не считать выпущенным до фактов в отчёте.
