provider "yandex" {
  cloud_id = var.cloud_id
  zone     = var.zone
}

locals {
  region       = substr(var.zone, 0, length(var.zone) - 2)
  ydb_endpoint = "grpcs://ydb.serverless.yandexcloud.net:2135"
  function_zip = "${path.module}/../../deploy/sam15-function.zip"
  web_root     = "${path.module}/../../web"
  site_object_types = {
    "index.html" = "text/html; charset=utf-8"
    "styles.css" = "text/css; charset=utf-8"
    "app.js"     = "text/javascript; charset=utf-8"
  }
}

resource "yandex_iam_service_account" "function" {
  name        = "sam15-function-${var.campaign}"
  folder_id   = var.folder_id
  description = "Runtime identity of the SAM15 terminal Cloud Function (${var.campaign})."
}

resource "yandex_iam_service_account" "gateway" {
  name        = "sam15-gateway-${var.campaign}"
  folder_id   = var.folder_id
  description = "Identity used by the SAM15 API Gateway to invoke the function and read the site bucket (${var.campaign})."
}

resource "yandex_resourcemanager_folder_iam_member" "function_ydb" {
  folder_id = var.folder_id
  role      = "ydb.editor"
  member    = "serviceAccount:${yandex_iam_service_account.function.id}"
}

resource "yandex_resourcemanager_folder_iam_member" "function_logging" {
  folder_id = var.folder_id
  role      = "logging.writer"
  member    = "serviceAccount:${yandex_iam_service_account.function.id}"
}

resource "yandex_resourcemanager_folder_iam_member" "function_storage" {
  folder_id = var.folder_id
  role      = "storage.viewer"
  member    = "serviceAccount:${yandex_iam_service_account.function.id}"
}

resource "yandex_resourcemanager_folder_iam_member" "gateway_invoke" {
  folder_id = var.folder_id
  role      = "functions.functionInvoker"
  member    = "serviceAccount:${yandex_iam_service_account.gateway.id}"
}

resource "yandex_resourcemanager_folder_iam_member" "gateway_storage" {
  folder_id = var.folder_id
  role      = "storage.viewer"
  member    = "serviceAccount:${yandex_iam_service_account.gateway.id}"
}

resource "yandex_ydb_database_serverless" "sam15" {
  name                = "sam15-${var.campaign}"
  folder_id           = var.folder_id
  location_id         = local.region
  description         = "SAM15 annotation terminal storage (${var.campaign})."
  deletion_protection = true
}

resource "yandex_logging_group" "sam15" {
  count       = var.enable_logging ? 1 : 0
  name        = "sam15-${var.campaign}"
  folder_id   = var.folder_id
  description = "API Gateway and function logs of the SAM15 terminal (${var.campaign})."
}

resource "yandex_storage_bucket" "artifacts" {
  bucket    = "${var.bucket_name}-artifacts"
  folder_id = var.folder_id
}

resource "yandex_storage_object" "function_zip" {
  bucket       = yandex_storage_bucket.artifacts.bucket
  key          = "sam15-function.zip"
  source       = local.function_zip
  source_hash  = filesha256(local.function_zip)
  content_type = "application/zip"
}

resource "yandex_function" "sam15" {
  name               = "sam15-terminal-${var.campaign}"
  folder_id          = var.folder_id
  description        = "SAM15 annotation terminal HTTP API (${var.campaign})."
  runtime            = "python312"
  entrypoint         = "sam_terminal.handler.handler"
  memory             = 256
  execution_timeout  = "15"
  service_account_id = yandex_iam_service_account.function.id
  user_hash          = var.function_version

  environment = {
    SAM15_YDB_ENDPOINT = local.ydb_endpoint
    SAM15_YDB_DATABASE = yandex_ydb_database_serverless.sam15.database_path
    SAM15_CAMPAIGN     = var.campaign
  }

  package {
    bucket_name = yandex_storage_bucket.artifacts.bucket
    object_name = yandex_storage_object.function_zip.key
    sha_256     = yandex_storage_object.function_zip.source_hash
  }

  dynamic "log_options" {
    for_each = var.enable_logging ? [1] : []
    content {
      log_group_id = yandex_logging_group.sam15[0].id
      min_level    = "INFO"
    }
  }
}

resource "yandex_storage_bucket" "site" {
  bucket    = var.bucket_name
  folder_id = var.folder_id
}

resource "yandex_storage_object" "site" {
  for_each     = local.site_object_types
  bucket       = yandex_storage_bucket.site.bucket
  key          = each.key
  source       = "${local.web_root}/${each.key}"
  source_hash  = filesha256("${local.web_root}/${each.key}")
  content_type = each.value
}

resource "yandex_api_gateway" "sam15" {
  name        = "sam15-${var.campaign}"
  folder_id   = var.folder_id
  description = "Public entrypoint of the SAM15 annotation terminal (${var.campaign})."
  spec = templatefile("${path.module}/api.yaml.tftpl", {
    campaign           = var.campaign
    function_id        = yandex_function.sam15.id
    bucket_name        = yandex_storage_bucket.site.bucket
    service_account_id = yandex_iam_service_account.gateway.id
  })

  dynamic "log_options" {
    for_each = var.enable_logging ? [1] : []
    content {
      log_group_id = yandex_logging_group.sam15[0].id
      min_level    = "INFO"
    }
  }
}
