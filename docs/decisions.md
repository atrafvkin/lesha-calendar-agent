# решения

2026-11-20

1. сохраняем предложенный стек. python 3.12.13, aiogram 3.33.0, fastapi 0.165.0, sqlalchemy 2.0.58, alembic 1.20.1, psycopg 3.3.9, authlib 1.9.10, cryptography 47.0.0. полный разрешённый граф: `uv.lock`. используется установленный uv, без глобальной установки инструментов.
2. aiogram отвечает за типы update и bot api; детерминированный сервис меню вызывается из fastapi напрямую. это позволяет атомарно сохранять действие и исходящий ответ в postgres без несогласованного memory fsm.
3. authlib формирует oauth и pkce, httpx получает список календарей. обычный пользовательский oauth, не service account.
4. database credentials передаются через ссылку railway `${{Postgres.DATABASE_URL}}`. postgres и его volume принадлежат только этому проекту.
5. настройка раздела и занятости независимы. новые календари не настроены, busy=false. при явном назначении раздела «моё расписание» busy становится true, остальных разделов false; затем пользователь может изменить busy отдельной кнопкой. обновление списка сохраняет оба параметра.
6. timezone хранится как iana. обновление владельца при старте только insert-if-absent. никакого повторного применения defaults при деплое.
7. секреты в railway variables, шифрование fernet до записи в postgres. ключ не генерируется при старте и не пересоздаётся при повторном деплое.
8. миграция имеет shell timeout 120 секунд, sql lock timeout 15 секунд, statement timeout 90 секунд и railway pre-deploy timeout 150 секунд. ошибка не допускает выпуск.
9. исходящие сообщения имеют ограничение exactly-once, описанное в архитектуре. сохранённое действие повторно не исполняется, сбой до commit не помечается завершённым.
10. выбор короткого описания через сохранённое состояние с ttl 15 минут. это технический ttl интерфейса этапа 1, не решение о времени жизни будущих черновиков.
11. healthcheck railway проверяет только готовность нового выпуска; постоянный мониторинг этим не настроен.

## где менять правила

- длительность, время и политика: `UserRules` в `app/rules.py` и поля `owners`. изменение defaults влияет только на новых владельцев. для изменения уже сохранённых значений нужна явная операция над конкретным владельцем, не сброс на startup.
- разделы: `Section`, mapping в `messages.json`, при изменении сохранённых кодов нужна миграция.
- шаблоны и подписи: `app/messages.json`; код опирается на устойчивые ключи.
- пользовательские значения: только postgres. скрытые env-overrides пользовательских предпочтений не добавлять.
- каждое новое правило: небольшая правка, соответствующий тест риска и новая запись здесь.

## открытые продуктовые решения

не согласованы: смешанные семейные календари; горизонт конфликтов бесконечных серий; срок отслеживания будущих изменений; начало и конец повторения без явных указаний. произвольных значений по умолчанию для них нет.

## официальные источники, проверены 2026-11-20

- [telegram webhook и secret_token](https://core.telegram.org/bots/api#setwebhook)
- [aiogram webhook](https://docs.aiogram.dev/en/latest/dispatcher/webhook.html)
- [google server oauth](https://developers.google.com/identity/protocols/oauth2/web-server)
- [google refresh token: external testing истекает через 7 дней](https://developers.google.com/identity/protocols/oauth2)
- [calendar scopes](https://developers.google.com/workspace/calendar/api/auth)
- [railway config as code](https://docs.railway.com/config-as-code/reference)
- [railway pre-deploy и timeout](https://docs.railway.com/deployments/pre-deploy-command)
- [railway healthchecks](https://docs.railway.com/deployments/healthchecks)

12. при проверке реальной консоли обнаружена отмена config-as-code для новых сервисов. первоначальный railway.json удалён до деплоя. используем действующий service api через railway mcp, точный несекретный payload сохранён в deploy/railway-service.json. файл не читается railway автоматически. для изменения применить его через update-service и проверить поля через describe-service. отдельная iac-платформа не вводится. источник: https://docs.railway.com/infrastructure-as-code (новые сервисы не принимают railway.json, старые перестают читать его 2026-12-01).

13. фактический режим google: external/production, один разрешённый владелец в приложении. scopes: чтение calendar list и calendar events; другие api не подключаем. условия и перевод в production подтверждены владельцем отдельно. публичные статические страницы `/` и `/privacy` нужны для корректного google branding. verification для ограниченной аудитории необязательна, предупреждение google и лимит 100 пользователей сохраняются: https://support.google.com/cloud/answer/13464323.
14. назначения календарей сохранены по явному ответу владельца: три календаря в личном расписании с busy=true, по одному в разделах оли, домашнего персонала и просмотра с busy=false. все notify_changes=false. названия, id и персональные описания хранятся только в production-базе.

15. живая проверка повторного деплоя выявила суточный rate limit у `setMyName`. startup теперь сравнивает имя и команды с текущими значениями и выполняет setters только при изменении. `TelegramRetryAfter` для оформления не препятствует регистрации webhook. обязательные ошибки webhook по-прежнему останавливают запуск, детали исключений не печатаются. регрессионные тесты проверяют повторный старт и rate limit.
