# SAM15 — терминал сбора PAD-разметки текста

Репозиторий содержит исходный код веб-интерфейса и backend-сервиса для сбора
человеческих оценок текстов по трём шкалам PAD (Pleasure — Arousal — Dominance)
через визуальные SAM-шкалы 1–9. Система развёрнута в Yandex Cloud и работает
по полному циклу: открытие формы → заполнение → валидация → сохранение в YDB →
контроль качества → экспорт результатов.

Этот репозиторий подготовлен для ревью: здесь frontend/backend, инфраструктура
как код, схема данных, примеры обезличенных записей и инструкция по проверке
рабочего сценария.

## Содержание

- [Архитектура](#архитектура)
- [Структура репозитория](#структура-репозитория)
- [Паспорт облачных сервисов](#паспорт-облачных-сервисов)
- [Структура данных в YDB](#структура-данных-в-ydb)
- [Примеры данных](#примеры-данных)
- [Полный рабочий сценарий](#полный-рабочий-сценарий)
- [Контроль качества](#контроль-качества)
- [Пересчёт шкал SAM 1–9 ↔ PAD −1…+1](#пересчёт-шкал-sam-19--pad-11)
- [Проверка записей в YDB](#проверка-записей-в-ydb)
- [Локальное тестирование](#локальное-тестирование)
- [Развёртывание](#развёртывание)

## Архитектура

```
Пользователь
     │
     ▼
┌─────────────────┐     ┌─────────────────┐     ┌─────────────────┐
│  Object Storage │◄────│   API Gateway   │────►│ Cloud Function  │
│ (static web/)   │     │  (HTTPS,        │     │ (Python 3.12,   │
│                 │     │   /api/* → CF)  │     │  sam_terminal)  │
└─────────────────┘     └─────────────────┘     └────────┬────────┘
                                                         │
                                                         ▼
                                                  ┌─────────────┐
                                                  │  Serverless │
                                                  │     YDB     │
                                                  └─────────────┘
```

1. **Object Storage** — приватный бакет, в котором лежат `index.html`, `app.js`,
   `styles.css`. API Gateway отдаёт статику наружу.
2. **API Gateway** — единственная публичная HTTPS-точка входа. Проксирует
   запросы `/api/*` в Cloud Function, отдаёт всё остальное из бакета.
3. **Cloud Function** — Python 3.12, точка входа `sam_terminal.handler.handler`.
   Содержит HTTP API, бизнес-логику сессий, выдачи страниц, валидации и
   фильтров качества.
4. **Serverless YDB** — база данных с таблицами `sessions`, `pages`,
   `page_items`, `responses`, `quality_events`, `texts`.

## Структура репозитория

```
.
├── web/                    # статический frontend (HTML/JS/CSS)
├── src/
│   ├── sam_terminal/       # backend: handler, domain, repository, quality
│   └── sam15_gold.py       # слияние clean-экспорта в gold-набор проекта
├── scripts/
│   ├── deploy.py           # упаковка и Terraform-выкат
│   ├── terminal.py         # operator CLI: import/status/check/export
│   ├── cloud_e2e.py        # автоматическая облачная приёмка (test-only)
│   └── check_ydb.py        # чтение YDB после ручных кликов
├── tests/                  # unit/API/интеграционные тесты
├── infra/main/             # Terraform-модуль всего стека
├── data/                   # банки текстов pilot/main и golden-якоря
├── examples/               # обезличенные примеры данных из YDB
└── requirements.txt
```

## Паспорт облачных сервисов

| Сервис | Назначение в проекте | Что реализовано |
|---|---|---|
| **Object Storage** | Хранение статического frontend и артефакта функции | Приватный бакет `<your-site-bucket>`; статика отдаётся только через API Gateway. Артефакты функции хранятся в отдельном приватном бакете `<your-site-bucket>-artifacts`. |
| **API Gateway** | Единая публичная HTTPS-точка входа | Спецификация `infra/main/api.yaml.tftpl`: rate limit 10 rps, `/api/*` → Cloud Function, всё остальное → Object Storage. Логирование запросов в Cloud Logging (без тел запросов). |
| **Cloud Function** | Backend HTTP API | Runtime `python312`, entrypoint `sam_terminal.handler.handler`. Переменные окружения `SAM15_YDB_ENDPOINT`, `SAM15_YDB_DATABASE`, `SAM15_CAMPAIGN` выставляет Terraform. Функция работает от сервисного аккаунта с ролью `ydb.editor`. |
| **Serverless YDB** | Хранилище сессий, страниц, ответов и событий качества | База с публичным gRPC endpoint. Доступ только по IAM. DDL — `src/sam_terminal/schema.yql`. |
| **Terraform** | Инфраструктура как код | Модуль `infra/main/` создаёт все ресурсы кампании (`pilot`/`main`) в отдельных workspaces. Состояние хранится в S3-бакете оператора (в репозитории не публикуется). |
| **Cloud Logging** | Логи шлюза и функции | Группа `sam15-<campaign>`. Включается переменной `enable_logging` (при недоступности Logging API можно выкатить с `--no-logging`). |

## Структура данных в YDB

DDL находится в `src/sam_terminal/schema.yql` и продублирован в
`examples/schema.yql`.

| Таблица | Назначение | Ключевые поля |
|---|---|---|
| `sessions` | Анонимные сессии разметчиков | `campaign`, `token_hash`, `created_at`, `pages_submitted`, `status`, `recent_misses` |
| `pages` | Выданные и отправленные страницы (5 текстов) | `page_id`, `token_hash`, `status`, `issued_at`, `expires_at`, `submitted_at`, флаги качества |
| `page_items` | Состав страницы: позиция → text_id | `page_id`, `position`, `text_id`, `kind` (`real`/`golden`/`repeat`) |
| `responses` | Отдельные оценки P/A/D | `page_id`, `position`, `text_id`, `kind`, `p`, `a`, `d`, `excluded`, `reasons` |
| `quality_events` | События блокировки/предупреждения | `campaign`, `token_hash`, `page_id`, `reason` |
| `texts` | Банк текстов кампании | `campaign`, `text_id`, `text`, `kind`, `quintile`, `golden_rule`, `active` |

Поле `token_hash` — SHA-256 от cookie-токена сессии; в экспорте оно заменяется
на короткий `session_id`, чтобы аннотаторы не могли быть идентифицированы.

## Примеры данных

В `examples/` лежат обезличенные синтетические примеры:

- `schema.yql` — DDL таблиц.
- `sample-ydb-sessions.json`, `sample-ydb-pages.json`, `sample-ydb-responses.json`
  — примеры строк из YDB.
- `sample-export-raw.tsv` — сырой экспорт: включает все ответы, в том числе
  исключённые (быстрые, golden-промахи).
- `sample-export-clean.tsv` — очищенный экспорт: только принятые `real`-оценки,
  которые идут в gold-набор.

## Полный рабочий сценарий

Пошаговая инструкция для ручной проверки — в [`DEMO.md`](DEMO.md).

1. Пользователь открывает публичный URL API Gateway.
2. Если cookie нет, backend создаёт анонимную сессию (`POST /api/session`,
   ответ 201, HttpOnly cookie).
3. Пользователь видит гейт 18+ (native `required` блокирует submit без галочки).
4. `GET /api/page` выдаёт страницу из 4 реальных текстов + 1 golden-контроль.
   Тексты бронируются на 24 часа (`expires_at`).
5. Пользователь выбирает позиции на трёх SAM-шкалах для каждого текста
   (всего 5 × 3 = 15 radio-кнопок) и нажимает «Отправить».
6. `POST /api/page/{page_id}` валидирует:
   - все 15 оценки присутствуют и лежат в 1…9;
   - страница существует и не просрочена;
   - страница ещё не отправлена (идемпотентность: повтор → `duplicate=true`).
7. Backend записывает 5 строк в `responses` и обновляет `pages`.
8. Quality-правила помечают страницу/сессию, если нужно.
9. После 8 страниц (main) или исчерпания банка (pilot) сессия завершается.
10. Оператор запускает `terminal.py export`, получает `raw`/`clean` TSV;
    `clean` можно слить в gold-набор через `sam15_gold.build_sam15`.

## Контроль качества

Реализовано два механизма:

### 1. Проверка слишком быстрых ответов

Страница, заполненная быстрее 90 секунд (`submitted_at - issued_at < 90 s`),
помечается `quality_speed = true` и исключается из `clean`-экспорта.

Код: `src/sam_terminal/quality.py`, функция `check_speed`.

### 2. Контрольные (golden) вопросы

На каждой странице 1 текст-якорь с известным диапазоном допустимых оценок.
Если оценка выходит за диапазон — это промах (`quality_golden_miss = true`).
Если в последних 5 страницах 2 промаха — сессия блокируется, событие
`golden_2_of_5` записывается в `quality_events`, все последующие страницы
этой сессии исключаются из `clean`.

Код: `src/sam_terminal/quality.py`, функции `check_golden` и
`check_recent_misses`.

## Пересчёт шкал SAM 1–9 ↔ PAD −1…+1

В интерфейсе разметчик видит привычные девятипозиционные SAM-шкалы:

| SAM | PAD |
|:---:|:---:|
| 1 | −1.00 |
| 2 | −0.75 |
| 3 | −0.50 |
| 4 | −0.25 |
| 5 | 0.00 |
| 6 | +0.25 |
| 7 | +0.50 |
| 8 | +0.75 |
| 9 | +1.00 |

Формула:

```
PAD = (SAM − 5) / 4
```

Например, оценка `P=7, A=5, D=3` в YDB сохраняется как `p=7, a=5, d=3`, а в
gold-набор и в исследование попадает как `P=+0.50, A=0.00, D=−0.50`.

Такой выбор сделан потому, что:

- 1–9 удобнее человеку (визуальные позиции SAM).
- −1…+1 — стандартное нормированное пространство PAD, в котором работают
  модели (`padd.corpus`) и с которым сравниваются другие корпуса.

Преобразование выполняется при экспорте/слиянии в gold, а не в интерфейсе:
`src/sam15_gold.py` читает `scale="sam9"` и нормирует в `[-1, 1]`.

## Проверка записей в YDB

### Через веб-консоль Yandex Cloud

1. Откройте [console.yandex.cloud](https://console.yandex.cloud/) → ваш каталог.
2. **Yandex Managed Service for YDB** → выберите serverless-базу `sam15-<campaign>`.
3. Перейдите во вкладку **Query** (или **Редактор запросов**).
4. Выполните запросы:

```sql
-- Общее число записей
SELECT
    (SELECT COUNT(*) FROM sessions WHERE campaign = 'pilot') AS sessions,
    (SELECT COUNT(*) FROM pages WHERE campaign = 'pilot') AS pages,
    (SELECT COUNT(*) FROM pages WHERE campaign = 'pilot' AND status = 'submitted') AS submitted_pages,
    (SELECT COUNT(*) FROM responses WHERE campaign = 'pilot') AS responses;
```

```sql
-- Последние отправленные страницы
SELECT page_id, token_hash, status, submitted_at,
       quality_speed, quality_golden_miss,
       quality_exclude_page, quality_reasons
FROM pages
WHERE campaign = 'pilot'
ORDER BY submitted_at DESC
LIMIT 10;
```

```sql
-- Последние ответы
SELECT page_id, position, text_id, kind, p, a, d,
       submitted_at, excluded, reasons
FROM responses
WHERE campaign = 'pilot'
ORDER BY submitted_at DESC
LIMIT 20;
```

```sql
-- Сводка по качеству
SELECT quality_speed, quality_golden_miss, quality_exclude_page,
       quality_exclude_session, COUNT(*) AS cnt
FROM pages
WHERE campaign = 'pilot'
GROUP BY quality_speed, quality_golden_miss,
         quality_exclude_page, quality_exclude_session;
```

### Через скрипт

Установите зависимости:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Получите IAM-токен и запустите:

```bash
export SAM15_YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
export SAM15_YDB_DATABASE=/ru-central1/b1g.../etn...
export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
python scripts/check_ydb.py --campaign pilot
```

Скрипт только читает данные и выводит таблицы: последние сессии, страницы,
ответы, сводку качества, общие счётчики.

## Локальное тестирование

Большинство тестов работают офлайн (in-memory репозиторий). Live-тесты
YDB пропускаются, если не заданы `SAM15_YDB_ENDPOINT` и `SAM15_YDB_DATABASE`.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Развёртывание

> Этот раздел для справки. Для ревью достаточно уже развёрнутого стека.

1. Заполните `infra/main/terraform.tfvars`:

```hcl
folder_id   = "<folder-id>"
cloud_id    = "<cloud-id>"
bucket_name = "<your-site-bucket>"
```

2. Упакуйте функцию (требуется Linux x86_64 + Python 3.12):

```bash
python scripts/deploy.py package
```

3. Разверните:

```bash
export YC_TOKEN=$(yc iam create-token)
python scripts/deploy.py deploy --campaign pilot --yes
python scripts/deploy.py outputs --campaign pilot
```

4. Примените схему и импортируйте тексты:

```bash
export SAM15_YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
export SAM15_YDB_DATABASE=<database из outputs>
export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
python -c "from sam_terminal.ydb_repository import YdbRepository; r = YdbRepository.from_env(); r.apply_schema(); r.close()"
python scripts/terminal.py import-texts --campaign pilot
```

Подробная инструкция для оператора — в `docs/SAM15-TERMINAL.md`.
