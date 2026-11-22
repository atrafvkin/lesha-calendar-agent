# часть e: общий аудит и рабочий режим

22.11.2026. финальный source65154fe71db1aa13ca68b8eb3469c0b348511971,
deployment8dfa1f0d-f71e-4ba6-9bc9-8258de0e7b01 success. все продуктовые флаги включены,
режимowner, url-probe выключен и404.323теста полного ci с postgres18, миграции и docker прошли.

проверка зависимостей исправила cryptography47→50.0.2. повторный pip-audit не выявил известных
уязвимостей в locked production packages. ключи и формат fernet не менялись; реальная база,
oauth refresh и сохранённые настройки читаются после обновления. tracked secret pattern scan0.
устаревшие тексты интерфейса о неподдерживаемых pdf/изображениях/ссылках исправлены.
добавлен безопасный read-only final_ops без содержимого календарей и секретов.

00:31:03Z после повторного deploy: voice/image/recurring/pdf/url/schedule/sync/notificationstrue,
owner,101delivered,last_success00:30:28Z,unavailable[]. active_requests0,24операции test_cleaned.
16сообщений завершённых заявок удалены, из них4финальных; временных файлов0. два штатных
постоянных jobs pending, ошибок/просрочки0. все6рабочих настроек сохранены; тестовыйview/busyfalse/
notifyfalse. общийhash05fec62495b6455d598d1872cfb8f55e8a82d0762a1587f156ace55f3d8ae72b.

старые известные тестовые записи и probe удалены в частяхa/b, pdf/url не создавали записей.
дополнительной массовой очистки независимых telegram сообщений не выполнялось.
при ошибке/конфликте/неизвестном результате диалог не удаляется. удаление48часов и сетевые
неопределённости отражены в итоговом отчёте. следующая утренняя сводка22.11.2026 07:00(utc+3),
её реальное наступление ещё не наблюдалось; контролируемые проверки прошли.

сводный статус и ограничения: [final-production-report.md](final-production-report.md).
обязательных ручных действий владельца нет.

после окончательного deploy verify_connection подтвердил scopes_correct/refresh_saved/expiry_advanced,
preferences_unchanged/expected_hash_matched=true; webhook_correct=true,pending0,errorfalse.

финальная отдельная сверка google→render:source_matches_delivered=true,id101,unavailable[],
сегодняmine3events/olya0/household0; оба пустых раздела отображаются. probe_visible=false,
probe_status=cleaned,baseline_six_unchanged=true. это сверка свежего google с сохранённым
фактом доставки, не чтение пользовательского чата через запрещённый интерфейс.
