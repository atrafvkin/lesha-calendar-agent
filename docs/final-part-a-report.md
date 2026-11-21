# часть a: постоянное расписание

22.11.2026. первый выпуск: d2d8f2b93b78746677f13edff260c58e0b68b233, railway2b6e4126-5aac-4658-8efa-eb7ff098f3a6, success23:32:25Z. ci44961963299:252passed, миграции повторяемы, docker успешен; health/ready прошли. schedule_enabled/calendar_sync_enabled=true, на первом выпуске mode=test.

## фактическая доставка и обновление

при rolling deploy старый worker завершил новый неизвестный kind schedule без отправки: schedule job done, message id отсутствовал. задание повторно поставлено через wake_schedule на уже работающем новом runtime; это не ручной sendMessage. worker прочитал реальные google-календари и доставил сообщение101 в23:33:55Z (02:33:55мск), date2026-11-22, unavailable=[], next run_at23:38:55Z. source_matches_delivered=true, разделы mine3/olya0/household0, все три заголовка формируются и пустые разделы показаны.

живой schedule_probe создал одну маркированную встречу в тестовом календаре и временно включил только этот календарь в mine. scheduler отредактировал сообщение101, число событийmine4; свежий google-render совпал с digest доставки. перенос теста на30минут снова обновил101, digest совпал. cleanup удалил точный сохранённый test event и восстановил исходные section/busy/notify тестового календаря. повторный audit:101, mine3, probe_visible=false, probe_status=cleaned, источник совпадает. рабочие встречи не менялись.

дополнительно stage2_ops cleanup удалил6 ранее сохранённых тестовых записей по id+marker. запрос29232863 был завершён владельцем до этого выпуска: google подтвердил28.11.2026 06:40, parser_calls1, активных заявок0. полный hash семи настроек05fec62495b6455d598d1872cfb8f55e8a82d0762a1587f156ace55f3d8ae72b после теста совпал; google refresh/scopes подтверждены, webhook correct/pending0/error=false.

## модель и ограничения

настоящий ограниченный synthetic-вызов gpt-6-luna подтвердил AnalysisChoice: selected_ids=[0], input81/output34/total115. это отдельная проверка sdk/schema, не утренний запуск; фактический утренний анализ до07:00 ещё не выполнялся. в расписании модель выбирает только готовые проверенные замечания, факты/часы/ссылки строит код. при недоступности модели сводка остаётся без комментария.

контролируемые postgres-тесты проверяют07:00/catch-up, полночь, dst, restart, повтор, устаревший lease, google/gpt outage, точные id очистки и защиту финала до свежего расписания. настоящий запуск ровно07:00 не подменён ручным probe. следующий ожидаемый утренний запуск22.11.2026 07:00 Europe/Moscow.

обнаруженная несовместимость rolling deploy исправлена отдельным commit4357add: новые workers не берут неизвестные kind, постоянное schedule-задание восстанавливается при missing/done. regression test также имитирует старый worker. исправление выпущено: commit38b3a4bf2ebf370fb2badfb56b4453661b295cd6, deployment66989af8-d4c7-4ca0-924e-717257492c65 success. ci44962630469:253passed, повторяемые миграции и docker прошли. health/ready успешны. новый экземпляр подтвердил mode=owner, все прежние voice/image/recurring flags=true. после перезапуска сообщение101 сохранено, last_success23:41:33Z, следующий poll23:46:33Z, ошибок нет. google refresh и webhook проверены повторно: pending0, preferences hash совпадает. активных заявок0, единственное pending job является будущей проверкой расписания, временных файлов0. тестовый календарь view/busy=false/notify=false. часть a выпущена; фактический утренний запуск остаётся отдельным ещё не наступившим наблюдением.
