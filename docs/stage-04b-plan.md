# этап 4b: изображения telegram

2026-11-21. исходный runtime 748fab0, deployment fe7ebcf0; describe_service подтвердил точный pin и отсутствие staged changes. ветка codex/stage-04b-images от 69f94c8: тот же production-код плюс финальные документы 4a, origin совпадает. изучены текущие flow/parser/pipeline/voice/queue/cards/ui/writer и отчёты.

## минимальное расширение

telegram photo/document → encrypted metadata + persisted album → временные файлы → один responses multimodal parse → encrypted draft revision + usage → прежний checking/clarification/conflict/write/card. модель прежняя gpt-6-luna, без ocr и второго текстового разбора. источник image отделён от origin direct/forward. voice и recurring остаются включены.

один небольшой image adapter в существующем parser использует input_image с base64 data url, strict schema совместимую с ParsedEvent, store=false, без инструментов. short provenance-поля для даты добавляются только к visual proposal и проверяются кодом перед преобразованием в ParsedEvent. предыдущий черновик передаётся только при явно связанном уточнении. image usage сохраняется в draft_revisions, не теряется при последующей простой поправке.

## даты из разных источников

каждый image имеет собственную caption, received_at, original reference_at, origin, message id и snapshot пояса заявки. порядок альбома по message_id, не по порядку доставки. у visual proposal дата отмечена как pixels/caption/previous/unknown, с индексом изображения. для относительной даты из пикселей нужен видимый полный якорь с годом и допустимый относительный сдвиг; код вычисляет и сверяет результат. telegram reference никогда не используется для пикселей. неполный/неоднозначный визуальный якорь обнуляет дату и требует полной даты. caption-relative проверяется по собственному сохранённому reference_at соответствующего сообщения; дата пересылки здесь допустима. явная исправляющая caption имеет приоритет, противоречивые данные уточняются. ограничения до 90 дней и прежние проверки weekday/dst/полноты сохраняются.

## файлы и допуск

до скачивания: owner/private, feature flag, write mode, отсутствие неизвестной записи, одна активная заявка и явный reply для image-уточнения в awaiting. в режиме редактирования назначения календаря файл не анализируется. выбирается один наиболее подробный безопасный photo size. документы только jpeg/jpg/png/webp; heic/heif/pdf/gif/video/audio не конвертируются. mime/extension проверяются до загрузки, сигнатура/контейнер/декодирование после. pillow используется только как валидатор формата и размера, не ocr. анимации и декомпрессионные бомбы отклоняются; отдельный предел 40 мегапикселей и 16384 пикселя по стороне.

не более 5 изображений на заявку, 10 000 000 байт на файл и 30 000 000 суммарно. метаданные и фактический поток ограничены, превышение отклоняет весь набор. getFile использует только фиксированный origin telegram, без redirects, секретный url не сохраняется/не журналируется. временные файлы 0600, отдельный каталог 0700, finally и startup orphan cleanup. в postgres только зашифрованные метаданные/результат, не байты.

## устойчивый альбом

небольшая таблица image_groups связывает hash(owner/chat/media_group_id) с request и revision; идентификатор и участники находятся в encrypted payload. запись registry остаётся после завершения, поэтому повтор/позднее сообщение не создаёт новую заявку. участник уникален по telegram message_id, update также защищён общей таблицей telegram_updates. накопление под прежним owner lock, quiet window и минимальный период ожидания сохраняются в базе. отдельный image job видит сроки после рестарта и закрывает набор атомарно до скачивания.

telegram не даёт число участников или маркер конца альбома. после безопасного ожидания набор запечатывается. поздний новый участник до начала google-операции блокирует запись и явно просит переслать полный альбом; после уже начатой/завершённой записи сообщается об опоздавшей части, новая операция автоматически не создаётся. превышение количества/размера и неподдерживаемая часть не приводят к молчаливой обработке первых пяти. этот остаточный транспортный предел будет отражён в отчёте.

## jobs, checkpoints и расход

прежний worker 85 секунд/lease 120. скачивание всего набора до 30 секунд, openai до 40, общий image step до 80. revision и lease проверяются после загрузки и перед api, результат сохраняется до любого checking. до 3 разборов заявки и 2 оплаченных попыток одного image batch; счётчик сохраняется до api, sdk retries=0. временная ошибка имеет ограниченный retry, отмена/revision запрещают позднее применение. готовый результат никогда не скачивается и не анализируется повторно. сложное image-reply использует новый ограниченный batch; простой текст/голос не запускает visual parser. неизвестная google-операция сохраняет прежний id и тело.

авария после оплаты ответа до commit может повторить токены; после checkpoint этого нет. стоимость считается из возвращённого usage, отдельно от счёта. официальный standard short-context тариф gpt-6-luna: input $0.10, output $0.50, cached input $0.01 за миллион токенов, проверено 21.11.2026. detail=high для читаемого текста скриншотов, без original/max detail; выбор проверяется реальными синтетическими примерами.

## контроль, тесты, выпуск

до реализации обработчиков выполняется настоящий image-вызов существующим ключом/SDK из railway: синтетическое изображение → строгий ParsedEvent, без google-записи; результат и usage записываются в отчёт. только затем новые handlers. официальная документация подтверждает png/jpeg/webp и base64 input, общий API payload 512 mb; локальные пределы ниже. telegram getFile остаётся в пределах 20 mb.

сохраняются 123 проверки. новые unit/http/postgres: виды файлов, caption, forward и разделение дат, альбом 2–5/порядок/дубликат/рестарт/поздний участник/лимиты, invalid content, injection, clarification, cancel/late response, stale callback, api failure, checkpoint без повторного запроса и стабильная google-операция. ci с postgres 18, миграции upgrade/rerun/schema, production docker.

живая приёмка только в существующем test-режиме/календаре: полная встреча, отсутствующее время, caption-calendar, связанный альбом, визуальное завтра без якоря, конфликт, недельная серия, настоящий restart после visual checkpoint. синтетические материалы создаются локально без внешнего генератора. cleanup сохранённых id/markers, test busy=false, six baseline, notifications=0. затем owner + image + voice + recurring, точный source pin, health/ready/google/webhook/menu. pdf/ссылки/остальные функции не входят.

источники: [vision](https://developers.openai.com/api/docs/guides/images-vision), [модель](https://developers.openai.com/api/docs/models/gpt-6-luna), [pricing](https://developers.openai.com/api/docs/pricing#text-tokens), [telegram api](https://core.telegram.org/bots/api#getfile).
