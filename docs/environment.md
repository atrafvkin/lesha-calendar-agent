# окружение и подключение

| переменная | назначение |
|---|---|
| `DATABASE_URL` | обязательная ссылка на postgresql этого проекта |
| `OWNER_TELEGRAM_ID` | обязательный подтверждённый числовой id, не username |
| `TOKEN_ENCRYPTION_KEY` | обязательный постоянный fernet key, создан один раз |
| `WEBHOOK_SECRET` | обязательный случайный секрет заголовка telegram |
| `PUBLIC_BASE_URL` | обязательный https origin, без пути |
| `BOT_TOKEN` | секрет отдельного бота; отсутствие оставляет только http-основу |
| `GOOGLE_CLIENT_ID` | id web application oauth client данного проекта |
| `GOOGLE_CLIENT_SECRET` | секрет этого oauth client |
| `GOOGLE_CONSENT_MODE` | `production`, `testing` или `not_configured`; отражает проверенный режим в консоли |
| `PORT` | порт railway, сейчас 8080 |
| `TEST_DATABASE_URL` | только отдельная тестовая postgres для проверок, не production |

`OPENAI_API_KEY` не нужен. production секреты не хранить в исходниках, сообщениях чата или командной строке.

точный redirect uri:

```text
https://lesha-calendar-agent-production.up.railway.app/oauth/google/callback
```

telegram webhook:

```text
https://lesha-calendar-agent-production.up.railway.app/telegram/webhook
```

google: проект `charming-mile-515312-u7` с отображаемым именем `lesha-calendar-agent`, аккаунт владельца подтверждён в консоли. нужен calendar api, external consent, web application client с redirect выше. для долговременного личного использования предполагается publishing status production, без публичного распространения приложения. если остаётся testing, calendar refresh token истекает через 7 дней. production не гарантирует бессрочность: отзыв пользователем и другие ограничения google продолжают действовать. режим, клиент и само согласие отмечаются подтверждёнными только после проверки.

согласие выполняется по одноразовой кнопке в личном telegram-сеансе владельца. ни клиентский секрет, ни токены не отправлять в чат. вводить их прямо в variables выделенного railway-сервиса. после добавления переменных выполнить деплой.

для создания бота: botfather `/newbot`, отображаемое имя «Календарь Лёши», пробовать username `lesha_calendar_agent_bot`; если занят, добавить числовой суффикс. свободность имени пока не подтверждена. token сохранить непосредственно в `BOT_TOKEN` сервиса. затем `/start` в новом боте. другие боты и их webhook не изменять.
