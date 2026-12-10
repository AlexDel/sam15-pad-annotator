# Сценарий ручной проверки полного цикла

Этот файл — пошаговая инструкция для ревьюера/преподавателя: открыть UI,
заполнить форму и убедиться, что данные сохранились в YDB.

> Актуальные значения для текущего pilot-стека. Если стек будет
> пересоздан, замените URL и database path на новые.

- **URL:** `https://d5du9v6ktgssoreqndtl.p8361f8z.apigw.yandexcloud.net`
- **YDB endpoint:** `grpcs://ydb.serverless.yandexcloud.net:2135`
- **YDB database:** `/ru-central1/b1gn4c6bll4rbhpspt5f/etnvpgef1h68kt8rr67c`

## 1. Открыть форму

Откройте в браузере:

```
https://d5du9v6ktgssoreqndtl.p8361f8z.apigw.yandexcloud.net/
```

Ожидаемый результат: загружается страница с пятью текстами и тремя
SAM-шкалами (Pleasure, Arousal, Dominance) под каждым текстом.

## 2. Проверить валидацию гейта 18+

Попробуйте нажать «Отправить» без галочки «Мне есть 18 лет…».

Ожидаемый результат: браузер блокирует отправку (native `required`),
подсказка появляется у чекбокса.

## 3. Заполнить и отправить первую страницу

- Поставьте галочку 18+.
- Для каждого из 5 текстов выберите одну позицию на каждой из 3 шкал.
- Нажмите «Отправить».

Ожидаемый результат: появляется сообщение об успехе, счётчик прогресса
(«1 / 8»), загружается следующая страница.

## 4. Проверить запись в YDB через веб-консоль

1. [console.yandex.cloud](https://console.yandex.cloud/) → ваш каталог.
2. **Yandex Managed Service for YDB** → выберите базу `sam15-pilot`.
3. Вкладка **Query**.
4. Выполните:

```sql
SELECT
    (SELECT COUNT(*) FROM sessions WHERE campaign = 'pilot') AS sessions,
    (SELECT COUNT(*) FROM pages WHERE campaign = 'pilot' AND status = 'submitted') AS submitted_pages,
    (SELECT COUNT(*) FROM responses WHERE campaign = 'pilot') AS responses;
```

Ожидаемый результат: `sessions >= 1`, `submitted_pages >= 1`,
`responses = 5 * submitted_pages`.

Посмотреть детали:

```sql
SELECT page_id, token_hash, status, submitted_at,
       quality_speed, quality_golden_miss, quality_exclude_page, quality_reasons
FROM pages
WHERE campaign = 'pilot'
ORDER BY submitted_at DESC
LIMIT 5;
```

```sql
SELECT page_id, position, text_id, kind, p, a, d, submitted_at, excluded, reasons
FROM responses
WHERE campaign = 'pilot'
ORDER BY submitted_at DESC
LIMIT 10;
```

## 5. Проверить через скрипт

```bash
export SAM15_YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
export SAM15_YDB_DATABASE=/ru-central1/b1gn4c6bll4rbhpspt5f/etnvpgef1h68kt8rr67c
export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
python scripts/check_ydb.py --campaign pilot
```

Скрипт выведет таблицы: `counts`, `last_sessions`, `last_pages`,
`last_responses`, `quality_summary`.

## 6. Проверить фильтр быстрых ответов

Повторите шаг 3, но заполните и отправьте страницу менее чем за 90 секунд.

В YDB для этой страницы должно быть `quality_speed = true`,
`quality_exclude_page = true`, а в `responses` у всех 5 строк
`excluded = true`, `reasons = "speed<90s"`.

## 7. Проверить golden-контроль

Продолжайте заполнять страницы. На странице с `kind = 'golden'`
намеренно выберите оценки, заведомо непохожие на ожидаемые.

Если в последних 5 страницах будет 2 golden-промаха, сессия заблокируется:
в `quality_events` появится запись `golden_2_of_5`, статус сессии станет
`blocked`, новые страницы выдаваться не будут.

## 8. Экспорт (оператор)

После нескольких ручных отправок оператор может выгрузить данные:

```bash
export SAM15_YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
export SAM15_YDB_DATABASE=/ru-central1/b1gn4c6bll4rbhpspt5f/etnvpgef1h68kt8rr67c
export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
python scripts/terminal.py export --campaign pilot --output data
```

Появятся `data/sam15_pilot_raw.tsv` (все ответы с флагами) и
`data/sam15_pilot_clean.tsv` (только принятые real-оценки).
