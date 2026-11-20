# этап 4b: фотографии и скриншоты

2026-11-21. работа продолжается, production пока остаётся на этапе 4a.

## порядок и реальный контроль

изучение проекта и фактического source pin → docs/stage-04b-plan.md → настоящий image probe → реализация. probe выполнен в исходном основном контейнере этапа 4a до изменения обработчиков, без деплоя и без чтения секретов. через railway console files загружены только scripts/probe_image.py и синтетический probe.png, пользовательские изображения не использовались. sqlite/ocr/других сервисов нет.

один вызов responses.parse, gpt-6-luna, detail=high, strict ParsedEvent, store=false, no tools. модель получила base64 png 1100×700 и минимальный синтетический контекст; дата/время/длительность не дублировались в текстовом input. ответ: single, «Контроль картинки», 2026-11-28 03:10, duration=30, calendar_id=7, без missing/ambiguities. visual_probe_passed. google_writes=0.

фактический usage probe: input_tokens=2433, output_tokens=205 (reasoning=102), total_tokens=2638. input details: cache_write_tokens=2430, cached_tokens=0, ttl_30m_tokens=2430, ttl_12h_tokens=0. по официальному standard short-context тарифу input $0.10 / output $0.50 / cache read $0.01 / 30m cache write $0.125 за миллион, оценка $0.00040655 с учётом cache write; не счёт аккаунта. тариф проверен 21.11.2026: https://developers.openai.com/api/docs/pricing#text-tokens.

## реализация, проверки и приёмка

ещё выполняются. живые результаты, очистка и production будут добавлены после проверки.
