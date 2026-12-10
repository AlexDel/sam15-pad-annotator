# SAM15: терминал аннотирования — руководство оператора

Развёртывание и эксплуатация serverless-терминала SAM-доразметки в Yandex Cloud.
Вся инфраструктура описана в `sam15/infra/main/` (Terraform), упаковка и выкат — через
`sam15/scripts/deploy.py`. Токены и ключи в репозитории не хранятся: Terraform
берёт IAM-токен из окружения, функция ходит в YDB по сервисному аккаунту через
metadata-сервис.

## Архитектура

- **API Gateway** — единственная публичная точка входа: отдаёт статику из
  приватного бакета и проксирует `/api/*` в Cloud Function. На шлюзе включён
  rate limit (`rateLimit`, 10 rps) и запись логов в Cloud Logging (группа
  `sam15-<campaign>`) без тел запросов.
- **Cloud Function** (python312, вход `sam_terminal.handler.handler`) — HTTP API.
  Переменные окружения `SAM15_YDB_ENDPOINT`, `SAM15_YDB_DATABASE`,
  `SAM15_CAMPAIGN` выставляет Terraform.
- **Serverless YDB** — хранилище сессий, текстов, страниц и оценок. Публичный
  endpoint, доступ только по IAM (роль `ydb.editor` у сервисного аккаунта функции).
- **Object Storage** — приватный бакет со статическим клиентом (`sam15/web/`);
  читает его только сервисный аккаунт шлюза (роль `storage.viewer`).

Для каждой кампании (`pilot`, `main`) разворачивается независимый комплект
ресурсов; состояние Terraform разделено через workspaces.

## Требования

- `terraform` >= 1.5 и `yc` CLI, установленные локально.
- Python-окружение проекта (`.venv`) с зависимостями из `sam15/requirements.txt`.
- Сборка пакета функции (`deploy.py package` / `deploy`) — только на **Linux x86_64
  с Python 3.12** (рантайм функции): `pip install` ставит бинарные wheel (grpcio)
  под платформу оператора, поэтому ZIP, собранный на macOS/Windows, упадёт при
  импорте в облаке. Скрипт проверяет платформу и на другой ОС/архитектуре
  завершается с ошибкой до установки зависимостей.

### Аутентификация yc

```bash
yc init                       # или: yc config profile create sam15
yc config list                # проверить cloud-id / folder-id / пользователя
```

Токен для Terraform выдаётся короткоживущий, в файлы не записывается:

```bash
export YC_TOKEN=$(yc iam create-token)
```

Если `registry.terraform.io` недоступен из вашего региона (геоблокировка
HashiCorp), настройте официальное зеркало провайдера — файл `~/.terraformrc`
(или `TF_CLI_CONFIG_FILE`):

```hcl
provider_installation {
  network_mirror {
    url     = "https://terraform-mirror.yandexcloud.net/"
    include = ["registry.terraform.io/yandex-cloud/yandex"]
  }
  direct {
    exclude = ["registry.terraform.io/yandex-cloud/yandex"]
  }
}
```

### Состояние Terraform (S3 backend)

Состояние хранится в Object Storage: bucket `<your-state-bucket>`
(версионирование включено), ключ `sam15/terraform.tfstate`, workspace кампании —
`env:/<campaign>/sam15/terraform.tfstate`. Bucket, сервисный аккаунт
`sam15-tfstate` (роль `storage.editor` только на этот bucket) и его HMAC-ключ
описаны в bootstrap-стеке `sam15/infra/state/` (у него локальный state — при
потере достаточно пересоздать bucket и ключ).

Для работы нужен файл `sam15/infra/main/backend.hcl` (в `.gitignore`, права 600),
заполняется из outputs bootstrap-стека:

```bash
terraform -chdir=sam15/infra/state output -raw state_access_key   # → access_key
terraform -chdir=sam15/infra/state output -raw state_secret_key   # → secret_key
```

`deploy.py deploy` сам передаёт `-backend-config=backend.hcl` при init. Ручной
init: `terraform -chdir=sam15/infra/main init -backend-config=backend.hcl`.

### Необходимые права на каталог

Аккаунту оператора на целевой каталог нужны роли (либо примитивная `admin`):

- `resource-manager.admin` — назначение IAM-привязок сервисным аккаунтам;
- `iam.serviceAccounts.admin` — создание сервисных аккаунтов;
- `ydb.admin` — создание serverless-базы;
- `functions.editor` — создание функции и версий;
- `api-gateway.editor` — создание API-шлюза;
- `storage.admin` — создание бакета и загрузка объектов;
- `logging.editor` — создание лог-группы.

## Переменные развёртывания

Создайте `sam15/infra/main/terraform.tfvars` (файл в `.gitignore`, не коммитить):

```hcl
folder_id   = "<folder-id>"
cloud_id    = "<cloud-id>"
bucket_name = "sam15-site-<уникальный-суффикс>"
```

`campaign` и `zone` (`ru-central1-a` по умолчанию) передаются скриптом/при
необходимости через `-var` или `TF_VAR_*`. Вместо файла можно экспортировать
`TF_VAR_folder_id`, `TF_VAR_cloud_id`, `TF_VAR_bucket_name`.

## Развёртывание (deploy)

```bash
# 1. Собрать ZIP функции (sam15/deploy/sam15-function.zip, каталог sam15/deploy/ в .gitignore)
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py package

# 2. План без изменений (init + validate + plan; apply не выполняется)
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py deploy --campaign pilot

# 3. Применить (только с явным --yes)
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py deploy --campaign pilot --yes

# 4. Несекретные выходы: base_url, database, endpoint, function_id, bucket
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py outputs --campaign pilot
```

`deploy` выбирает terraform-workspace по имени кампании (`pilot`/`main`), поэтому
стеки кампаний не пересекаются. Проверка живости после выката:

```bash
curl -s https://<base_url>/api/health
```

Если Cloud Logging API недоступен (сервисная деградация), выкат возможен без
лог-группы: `deploy --campaign pilot --yes --no-logging` (переменная
`enable_logging=false`). Функция и шлюз при этом не пишут логи; перевыкатите с
логированием, когда API восстановится.

## Схема БД и импорт текстов (import)

Локальные команды оператора ходят в YDB напрямую, поэтому нужны выходы
развёртывания и свежий IAM-токен:

```bash
export SAM15_YDB_ENDPOINT=$(PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py outputs --campaign pilot | sed -n 's/^endpoint = //p')
export SAM15_YDB_DATABASE=$(PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py outputs --campaign pilot | sed -n 's/^database = //p')
export SAM15_YDB_IAM_TOKEN=$(yc iam create-token)
```

`SAM15_YDB_IAM_TOKEN` — короткоживущий IAM-токен (~12 часов) для локальных команд
оператора; `YdbRepository.from_env()` подхватывает его автоматически. Токен не
записывается в файлы и не коммитится.

Один раз после развёртывания применить схему (`sam15/src/sam_terminal/schema.yql`):

```bash
PYTHONPATH=src:sam15/src .venv/bin/python -c \
  "from sam_terminal.ydb_repository import YdbRepository; r = YdbRepository.from_env(); r.apply_schema(); r.close()"
```

Импорт банков текстов (`sam15/data/{pilot,main}_texts.tsv` + `golden.tsv`):

```bash
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py import-texts --campaign pilot
```

## Статус кампании (status)

```bash
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py status --campaign pilot
```

Печатает покрытие по текстам (raw/clean/reserved/remaining) и сводку качества.
Проверка целостности: `terminal.py check --campaign pilot`.

## Экспорт результатов (export)

```bash
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/terminal.py export --campaign pilot --output sam15/data
```

Пишет `sam15_pilot_raw.tsv` и `sam15_pilot_clean.tsv` (оба шаблона покрыты
`.gitignore`). Файлы содержат ответы аннотаторов — хранить только в защищённом
месте, не коммитить.

## Резервное копирование (backup)

- **Данные**: регулярный `export` (raw + clean TSV) в защищённое хранилище —
  это основной backup ответов; serverless YDB дополнительно имеет встроенные
  резервные копии на стороне сервиса.
- **Состояние Terraform**: хранится в версионируемом bucket `<your-state-bucket>`
  (backend `s3`, см. «Состояние Terraform»). Восстановление — выбор предыдущей
  версии объекта `env:/<campaign>/sam15/terraform.tfstate` (консоль или
  `yc storage s3api list-object-versions`). Локальные файлы
  `sam15/infra/main/terraform.tfstate.d/` — разовый бэкап на момент миграции,
  актуальное состояние только в bucket.
- **Артефакт функции**: сохраняйте `sam15/deploy/sam15-function.zip` и его sha256
  (печатается при `package`) для каждого выката — нужен для rollback.

## Откат (rollback) повторным развёртыванием

Откат = повторный выкат предыдущего артефакта, инфраструктура не трогается:

```bash
git checkout <предыдущий-коммит>
PYTHONPATH=src:sam15/src .venv/bin/python sam15/scripts/deploy.py deploy --campaign pilot --yes
git checkout -
```

Terraform создаст новую версию функции из ZIP прежнего кода. Схема БД аддитивна,
поэтому откат кода безопасен; при несовместимом изменении схемы сначала
мигрируйте данные через export/import.

## Переход с pilot на main

1. Дождаться критериев приёмки pilot (покрытие ≥ 15 clean на текст, качество по
   `status`/`check`).
2. Развернуть main-комплект: `deploy --campaign main --yes` (отдельный
   workspace, свои функция/БД/бакет/шлюз).
3. Применить схему и импортировать `main`-банк (`import-texts --campaign main`).
4. Проверить `https://<base_url-main>/api/health` и пройти одну страницу вручную.
5. Раздать ссылку аннотаторам. Pilot-стек не удалять до конца разбора pilot-данных.

## Логи и мониторинг

- Логи шлюза и функции пишутся в лог-группу `sam15-<campaign>` (Cloud Logging);
  тела запросов и cookie не логируются — обработчик пишет только типы ошибок.
  При выкате с `--no-logging` (`enable_logging=false`) лог-группа не создаётся,
  и этот раздел неприменим, пока стек не перевыкатан с логированием.
- Просмотр: консоль Cloud Logging или
  `yc logging read --group-name sam15-pilot --since 1h`.
- Rate limit шлюза — 10 rps на все запросы; при росте аудитории поднимите
  значение в `sam15/infra/main/api.yaml.tftpl` и перевыкатите. (Yandex помечает
  `rateLimit` как deprecated в пользу Smart Web Security — при необходимости
  защиты от DoS рассмотрите профиль SWS.)

## Удаление инфраструктуры

Полный teardown через Terraform, в порядке ниже. **Destroy необратимо удаляет
базу YDB со всеми ответами аннотаторов** — сначала экспорт.

1. Экспорт результатов (см. «Экспорт результатов»): raw + clean TSV в
   защищённое место. Это единственное, что переживёт teardown.
2. Снимите защиту с базы: в `sam15/infra/main/main.tf` выставьте
   `deletion_protection = false` (resource `yandex_ydb_database_serverless`),
   затем примените:

   ```bash
   export YC_TOKEN=$(yc iam create-token)
   terraform -chdir=sam15/infra/main workspace select pilot
   terraform -chdir=sam15/infra/main apply \
     -var campaign=pilot -var bucket_name=<your-site-bucket> -var enable_logging=false
   ```

3. Удалите комплект кампании (повторите для `main`, если развёрнут; значения
   `-var` те же, что при deploy; `function_version` имеет default):

   ```bash
   terraform -chdir=sam15/infra/main destroy \
     -var campaign=pilot -var bucket_name=<your-site-bucket> -var enable_logging=false
   ```

   Бакеты сайта и артефактов удаляются вместе со стеком: их объекты —
   terraform-ресурсы и уничтожаются первыми в том же destroy.

4. Удалите state-backend (bootstrap). Версионированный bucket нельзя удалить,
   пока в нём объекты и версии, поэтому сначала в `sam15/infra/state/main.tf`
   добавьте `force_destroy = true` в ресурс bucket, затем:

   ```bash
   terraform -chdir=sam15/infra/state apply
   terraform -chdir=sam15/infra/state destroy
   ```

   Если провайдер откажется удалять версии, очистите bucket вручную
   (`yc storage s3api list-object-versions --bucket <your-state-bucket>` →
   удалить каждую версию и delete-marker) и повторите destroy.

5. Локальная зачистка: `sam15/infra/main/backend.hcl`,
   `sam15/infra/main/terraform.tfstate.d/` (бэкап до миграции), `sam15/infra/*/.terraform/`,
   `sam15/deploy/`. Коммиты с кодом и документацией остаются в git — вся история и
   процедура восстановления сохраняются.
