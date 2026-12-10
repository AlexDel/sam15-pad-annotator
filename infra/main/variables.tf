variable "folder_id" {
  type        = string
  description = "Yandex Cloud folder ID that hosts all SAM15 terminal resources."
}

variable "cloud_id" {
  type        = string
  description = "Yandex Cloud ID that owns the folder (used for audit and runbook checks)."
}

variable "campaign" {
  type        = string
  description = "Active SAM15 campaign served by this deployment."

  validation {
    condition     = contains(["pilot", "main"], var.campaign)
    error_message = "campaign must be \"pilot\" or \"main\"."
  }
}

variable "bucket_name" {
  type        = string
  description = "Globally unique Object Storage bucket name for the static terminal client."

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.bucket_name))
    error_message = "bucket_name must be a valid S3 bucket name (3-63 chars, lowercase)."
  }
}

variable "zone" {
  type        = string
  description = "Default availability zone for regional resources."
  default     = "ru-central1-a"
}

variable "function_version" {
  type        = string
  description = "Function version marker (user_hash); deploy.py passes the ZIP sha256 so code changes trigger a new version."
  default     = "v1"
}

variable "enable_logging" {
  type        = bool
  description = "Create the Cloud Logging group and attach log_options to the function and API Gateway. Disable only when the Logging API is unavailable."
  default     = true
}
