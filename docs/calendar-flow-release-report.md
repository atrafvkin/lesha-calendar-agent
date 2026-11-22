# календарный диалог a/b/c, 22.11.2026

работа продолжается. этот отчёт не объявляет все три части готовыми.

## исходное состояние

подтверждены runtime65154fe, deployment8dfa1f0d-f71e-4ba6-9bc9-8258de0e7b01,
owner, подключение google и шесть рабочих календарей. расписание105 доставлено,
есть одна незавершённая заявка владельца, она не сбрасывалась.

## часть a

первый выпуск: a6058c1e3ea8ee89eb009ab8e6c43eeadfffa4f4,
deployment8c7422b9-f9b3-45a9-abfa-a520e1438ae3 success.
ci45012972321: полный postgres-набор, миграции и docker успешны.
health/ready успешны. fallback personal сохраняется по id; typed field evidence,
общие даты/интервалы/длительность, html, простые уточнения без дополнительного gpt.

реальные вызовы текущей модели обнаружили два дополнительных противоречия типов:

- утро: дата22.11 и09–10 верны, но date_precision=unknown. usage2080/470,
  всего2550. исправление227f092 сверяет относительную дату с надёжной опорой.
- ремонт:14:00 приблизительно, видимый anchor21ноября и offset1 верны,
  но evidence.precision=yearless вместо relative. usage2845/826, всего3671.
  исправление1c8a383 вычисляет переход по видимому anchor, независимо от этой
  путаницы в классификации. без anchor дата получения изображения не применяется.

исправленный runtime1c8a3838ef01c1264ea9791b2b437135df0f2ca5,
deployment56208561-0d54-4f3b-b2a5-4c125f38a79b success, ci45013458146 success.
фиксированная подборка реальной gpt-6-luna после исправлений: все4 прошли.
утро09–10, название «сон», personal; вечер21–22, personal;
ремонт22ноября14–15, приблизительное время и default60минут; «после обеда» спросил только время.
usage input/output/total: утро2117/464/2581, вечер2118/217/2335,
ремонт2901/722/3623, послеобеда2106/400/2506. всего6вызовов с двумя исходными
диагностическими неуспехами, без бесконечных повторов.
исходный скриншот отсутствует: реконструкция текста не является визуальной приёмкой.

## часть b

выпущена: runtime5bee25e480859cb23ff2d53c660820410069f231,
deployment89cb5fae-e4f1-4118-87c5-cd8b20b8ce14 success, ci45014417253 success.
minute polling; обновление расписания после обнаруженных
изменений и записи бота; отдельные encrypted unread_items с состоянием доставки.
кнопка «увидел» не меняет google. список у расписания сохраняется после рестартов,
утренний перенос выполняется только после доставки доступного входа. нет120секундного ttl.
48-часовые ограничения учитываются через фактический delete/fold результат.
собственное эхо сверяется с конкретным подтверждённым projection и одноразовым operation id.
начальная загрузка/410 и переход со старых хешей описаний дают тихий baseline.

уведомления включаются отдельной узкой операторской командой flow_ops enable-notifications,
только mine/olya/household, кроме тестового. остальные свойства сравниваются до/после.
команда выполнена: personal id3; notify=true у2/3/4/5/6, false у1/7.
roles_hash dcc9ae33b5be64c134ebd69eea875a03726fd9c5913251dacb518e6566c5d8f3
сохранён до/после, режим owner. ci45013619428 для d0e352d: полный postgres-набор,
миграции и docker прошли; последующие небольшие правки проходят повторный ci.
flow_probe_b проверяет baseline/add/patch/cancel, конкретные различия и точное эхо
на одном сохранённом marked test id с очисткой; не подменяет владельца telegram.

## часть c

реализована, полная проверка продолжается; ещё не выпущена. таймеры от ack, независимые
ready, /requests, typed patch, явные правки и series scope, conditional patch/delete,
восстановление move, unread created с действиями. production пока остаётся на b.

техническая основа выбранной защиты последующих правок:
[условные изменения google](https://developers.google.com/workspace/calendar/api/guides/version-resources),
[штатный перенос](https://developers.google.com/workspace/calendar/api/v3/reference/events/move),
[частичная правка](https://developers.google.com/workspace/calendar/api/v3/reference/events/patch).


живая b-проба на runtime5bee25e: created/changed/concrete_diff/own_echo_suppressed/
subsequent_external_visible/cancelled/test_event_cleaned/calendar_preferences_unchanged=true.
telegram_dialog_test=false: это настоящие google api, не подмена сообщения владельца.
