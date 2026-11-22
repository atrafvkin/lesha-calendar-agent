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
| `OPENAI_API_KEY` | секрет для настоящего разбора текста через responses api |
| `OPENAI_MODEL` | модель разбора, сейчас `gpt-6-luna` |
| `EVENT_WRITE_MODE` | `off` запрещает запись; `test` ограничивает тестовым календарём; `owner` после приёмки |
| `RECURRING_ENABLED` | по умолчанию false; true после проверки этапа 3, действует вместе с режимом записи |
| `VOICE_ENABLED` | по умолчанию false; true после изолированной приёмки голоса, не влияет на текст |
| `OPENAI_TRANSCRIPTION_MODEL` | модель файлового распознавания, `gpt-transcribe` |
| `TEST_CALENDAR_ID` | локальный id отдельного тестового календаря для режима test |

для меню этапа 1 ключ openai не нужен; для контрольных запросов и разбора этапа 2 нужен действующий `OPENAI_API_KEY` с api-балансом. production секреты не хранить в исходниках, сообщениях чата или командной строке. ключ добавляется непосредственно в railway variables основного сервиса. модель и режим не заменяют сохранённые пользовательские настройки.

точный redirect uri:

```text
https://lesha-calendar-agent-production.up.railway.app/oauth/google/callback
```

telegram webhook:

```text
https://lesha-calendar-agent-production.up.railway.app/telegram/webhook
```

google: проект `charming-mile-515312-u7` с отображаемым именем `lesha-calendar-agent`. calendar api включён, external consent переведён в production с отдельного разрешения владельца. web application client создан с точным redirect выше. зарегистрированы только `calendar.calendarlist.readonly` и `calendar.events`. реальное согласие выдано владельцем после публикации; обмен и refresh проверяются в отчёте.

тестовое ограничение refresh token в 7 дней здесь не применяется. production не гарантирует бессрочность: отзыв пользователем и другие ограничения google продолжают действовать. приложение не проходило verification; для ограниченной аудитории google допускает работу с предупреждением и лимитом 100 пользователей. само приложение разрешает только один подтверждённый telegram id. источник: https://support.google.com/cloud/answer/13464323.

публичные страницы `/` и `/privacy` описывают фактические возможности и обработку данных; они указаны в google branding. никаких календарных данных на этих страницах нет.

согласие выполняется по одноразовой кнопке в личном telegram-сеансе владельца. ни клиентский секрет, ни токены не отправлять в чат. вводить их прямо в variables выделенного railway-сервиса. после добавления переменных выполнить деплой.

бот создан через официальный botfather в браузерном telegram: https://t.me/lesha_calendar_agent_bot, имя «Календарь Лёши». token передан прямо в `BOT_TOKEN` основного railway-сервиса. getMe, webhook и живое меню проверены. другие боты и их webhook не менялись.

railway console открывает shell со своим python. для диагностики приложения использовать `/app/.venv/bin/python`, без вывода переменных окружения, credentials и oauth callback query. многострочный ввод через автоматизацию консоли может потерять переводы строк; перед выполнением проверять получившуюся команду.

- `IMAGE_ENABLED`: false по умолчанию; true после приёмки включает фото/скриншоты и альбомы для владельца. модель прежняя `OPENAI_MODEL`, detail=high, дополнительных ключей или scopes нет.

## расписание

`SCHEDULE_ENABLED` (по умолчаниюfalse): постоянная дневная сводка и запуск07:00; включать на проверенном runtime с миграцией0004. `CALENDAR_SYNC_ENABLED` (по умолчаниюfalse): фоновое чтение актуального дня каждые5минут. изменение пояса/разделов и успешная заявка дополнительно будят тот же job. существующий OPENAI_MODEL используется один раз на локальную дату для строгого выбора замечаний. новые секреты и oauth scopes не требуются.

диагностика без отправок: `python -m app.schedule_ops` и `python -m app.schedule_probe audit`. первый выводит delivery/message id/run_at/usage без названий встреч, второй сравнивает свежий google-рендер с digest доставленной сводки. неизвестный результат первой отправки отображается uncertain и не повторяется вслепую.

`CHANGE_NOTIFICATIONS_ENABLED` (по умолчаниюfalse): incremental polling для календарей с сохранённым notify_changes=true. требует CALENDAR_SYNC_ENABLED=true; не включает флаги отдельных календарей. первое чтение тихое, polling5минут, временные уведомления удаляются через120секунд. схема postgres не меняется: шифрованное состояние в постоянном EventJob. app.calendar_sync_ops выводит безопасный аудит; app.calendar_sync_probe предназначен только для отдельного маркированного теста.

`PDF_ENABLED` (по умолчаниюfalse): отдельный адаптер pdf, включать после его ci и приёмки. файл до8mb,1–10страниц, текст до30000символов без молчаливого обрезания; до2вызовов модели/3скачиваний, subprocess10секунд wall/6секунд cpu/384mb memory linux. response output до7000токенов для списка максимум6событий, общий worker timeout80секунд; fallback вынесен в следующий проход. отдельные секреты не требуются, pypdf6 закреплён в uv.lock.

- `URL_ENABLED`: независимое включение публичных страниц, default false.
- `URL_PROBE_ENABLED`: фиксированные синтетические страницы для api-приёмки, default false;
  не содержит пользовательских данных, после проверки выключать.
