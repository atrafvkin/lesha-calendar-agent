# этап 1: фактическая приёмка

дата: 2026-11-20. статус: этап 1 завершён. реализация, живое подключение google, refresh, перезапуск и повторный деплой проверены.

## реально работает

- [бот](https://t.me/lesha_calendar_agent_bot): `/start`, `/menu`, inline-переходы, подключение google, календари, часовой пояс и статус. разрешён только подтверждённый владелец в private-чате.
- [https-сервис](https://lesha-calendar-agent-production.up.railway.app/): `/health` и `/ready` отвечают 200; readiness проверяет настоящий postgres и миграцию. `/privacy` доступна, личных данных на публичных страницах нет.
- google calendar api включён, web oauth client использует точный production redirect, pkce и одноразовый state. владелец лично выбрал аккаунт и выдал согласие. статус `connected` подтверждён в боте и базе.
- получены все 6 доступных календарей: фактические роли `owner` и `reader`. имена, id и описания не копируются в репозиторий.
- по явному ответу владельца три календаря включены в личное расписание с busy=true; по одному в разделах оли, домашнего персонала и просмотра с busy=false. все notify_changes=false. назначения выбраны через кнопки бота и сохраняются при обновлении списка.
- часовой пояс `Europe/Moscow`, длительность 60 минут, время будущей сводки 07:00. эти настройки сохраняются в postgresql. личные описания назначения пока не заданы владельцем.
- настоящий access token принудительно обновлён через штатный refresh flow, новым токеном успешно получен calendar list. refresh token сохранён зашифрованным, expiry сдвинулся вперёд, scopes совпали с двумя разрешёнными.
- `getMe` подтвердил username бота, `getWebhookInfo` подтвердил точный https endpoint, очередь 0, webhook без ошибки.

## повторяемость и проверки

код: `d1383d39c95992a2183847be39754ae590635675`.
[github actions](https://github.com/atrafvkin/lesha-calendar-agent/actions/runs/44740192787): success, **21 тест прошёл**, пропусков нет. настоящий postgres 18, повторная миграция и сравнение схемы без расхождений, docker image собран, ruff lint/format прошли.

изолированно проверены owner/private guards, чужие callback и группы, ttl/owner/replay oauth state, отмена согласия, pkce, пагинация, сохранение refresh token и запрет переноса между аккаунтами, 401 с refresh, 403, invalid_grant, изменение прав календаря, сохранение назначений и описания, конкурентный дубль, rollback до commit и повтор доставки. внешние google/telegram вызовы в этих тестах контролируемые; живые проверки перечислены отдельно выше.

живая проверка использует только основной app service:

```sh
/app/.venv/bin/python -m app.verify_connection
/app/.venv/bin/python -m app.verify_connection --expect-preferences <hash_первого_запуска>
```

команда не доступна через публичный endpoint. она обновляет access token, получает полный calendar list и проверяет настройки в транзакции; выводит агрегаты и hash вместо токенов, календарных имён и id. несовпадение ожидаемого hash завершает проверку ошибкой. проверка не читает и не изменяет события. после обновления списка, повторного деплоя и перезапуска назначения, busy/notify, описания и стабильные внутренние id совпали: `expected_hash_matched=true`, `preferences_unchanged=true`. timezone остался `Europe/Moscow`. после рестарта ещё раз выполнен настоящий refresh с `expiry_advanced=true`, calendar list получен без новой авторизации; очередь webhook 0. контрольная сумма сохранённых настроек: `a4adce9776279839d0fd01ead1fa16ff0bf9ca0331a9d47fe9efefc993f82b2a`.

при живой серии деплоев обнаружен суточный rate limit `setMyName`. исправлено: имя и команды сравниваются с текущими значениями, setters вызываются только при отличии; ограничение оформления не блокирует webhook. две регрессионные проверки включены в 21 тест. исправленный deployment `be7cd954-aa94-481d-80ed-28177e262dc2` успешен.

## внешние ресурсы

- [приватный github](https://github.com/atrafvkin/lesha-calendar-agent), main, автодеплой подключён. railway github app получил доступ только к этому новому репозиторию в дополнение к прежнему списку.
- [railway project](https://railway.com/project/046e96d1-5f6d-4bee-b6e1-da8b72eb55ee), production `ee730a0c-13ea-47d3-aaac-43103fcef283`.
- основной app service `66bed540-e58e-4854-b4ee-76f6a3206820`, один экземпляр, restart always, 1 vcpu/1 gb.
- postgres service `b50911cc-b51a-4e94-9f42-eb9eb3ef6c8b`, volume `66b41323-821d-417c-bdce-72510e63e8cf`, `/var/lib/postgresql/data`, 50000 mb. база не перезапускалась для проверок приложения.
- [google cloud project](https://console.cloud.google.com/apis/dashboard?project=charming-mile-515312-u7), display name lesha-calendar-agent.
- локальный проект: `/Users/travkin/Documents/ChatGPT/автоматизации/lesha-calendar-agent`.

railway service api задаёт dockerfile, pre-deploy `timeout 120 alembic upgrade head`, pre-deploy timeout 150 секунд, healthcheck `/ready` timeout 120 секунд. снимок настроек `deploy/railway-service.json` не подхватывается автоматически; применять через service api. устаревший railway.json не используется. readiness railway не заменяет постоянный мониторинг.

## oauth и безопасность

режим **external/production** подтверждён в google и в `GOOGLE_CONSENT_MODE`. условия api, user data policy и перевод в production одобрены владельцем; фактическое согласие аккаунта он выполнил сам. bot token и google client secret переданы непосредственно из браузера в railway variables, без локальных копий и вывода значений.

scopes: `calendar.calendarlist.readonly` и `calendar.events`. gmail, contacts, drive и административные права не запрашиваются. test-mode срок refresh token 7 дней не применяется; отзыв доступа и другие ограничения google остаются. приложение не проходило verification: google разрешает [ограниченную аудиторию без проверки](https://support.google.com/cloud/answer/13464323), с предупреждением и пределом 100 пользователей. прикладной доступ бота остаётся у одного владельца. [правила срока жизни токенов](https://developers.google.com/identity/protocols/oauth2).

ключ шифрования и webhook secret созданы один раз, сохраняются между деплоями. отслеживаемые файлы проверены по реальным bootstrap-ключам и маскированным признакам токенов, совпадений нет. runtime/build logs проверены без вывода секретов, совпадений нет.

## ограничения и остатки настройки

- реальных событий создано 0, изменено 0, удалено 0. чтение событий, gpt, создание встреч, сводки, уведомления и напоминания пока выключены.
- exactly-once недостижимо для sendMessage при потере сетевого ответа после успешной доставки; сохранённое действие не повторяется. детали в architecture.md.
- authlib сообщает deprecation warning своего httpx-адаптера. рабочий oauth/refresh проверен; переход на новый адаптер требует отдельной совместимой проверки.
- при первоначальной попытке другого railway deploy-инструмента остался незапущенный сервис `lesha-calendar-agent-source`, id `5a2b06eb-4d67-4154-8c80-c39c8f24986e`. у него нет volume, домена и deployment; он не участвует в работе. удаление требует отдельного подтверждения по правилам railway-инструмента, поэтому не включено в приёмку работающего сервиса.
- прежний вывод об отсутствии botfather в allowlist был ошибочным: его числовой id присутствует. бот создан через разрешённый пользователем браузерный telegram.

следующий этап: создание событий из текста и строгие уточнения с сохранённым черновиком. текущая работа не запускает этот этап автоматически.
