output "base_url" {
  description = "Public HTTPS URL of the terminal (API Gateway domain)."
  value       = "https://${yandex_api_gateway.sam15.domain}"
}

output "database" {
  description = "Serverless YDB database path (SAM15_YDB_DATABASE value)."
  value       = yandex_ydb_database_serverless.sam15.database_path
}

output "endpoint" {
  description = "Serverless YDB gRPC endpoint (SAM15_YDB_ENDPOINT value)."
  value       = local.ydb_endpoint
}

output "function_id" {
  description = "Cloud Function ID of the terminal API."
  value       = yandex_function.sam15.id
}

output "bucket" {
  description = "Object Storage bucket serving the static client."
  value       = yandex_storage_bucket.site.bucket
}
