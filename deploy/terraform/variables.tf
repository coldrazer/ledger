variable "name" {
  type    = string
  default = "receipt-ledger"
}
variable "env" {
  type    = string
  default = "production"
}
variable "region" {
  type    = string
  default = "us-west-2"
}
variable "domain" {
  description = "The app's public name, e.g. app.example.com (point it at the load balancer)."
  type        = string
}
variable "certificate_arn" {
  description = "ACM certificate for var.domain, in var.region."
  type        = string
}
variable "inbound_domain" {
  description = "Domain whose forwarded email reaches /api/inbound (shown to customers as their forwarding address)."
  type        = string
  default     = ""
}
variable "image_tag" {
  description = "Tag of the image in the ECR repository to run."
  type        = string
}
variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}
variable "nat_per_az" {
  description = "One NAT gateway per zone (survives a zone outage) instead of one shared."
  type        = bool
  default     = true
}
variable "db_instance_class" {
  type    = string
  default = "db.t4g.medium"
}
variable "db_storage_gb" {
  type    = number
  default = 50
}
variable "db_multi_az" {
  type    = bool
  default = true
}
variable "db_backup_days" {
  description = "Point-in-time recovery window, in days."
  type        = number
  default     = 14
  validation {
    condition     = var.db_backup_days >= 7 && var.db_backup_days <= 35
    error_message = "Keep at least 7 days of point-in-time recovery (RDS allows up to 35)."
  }
}
variable "object_lock_days" {
  description = "Days every stored file and packet version is protected from deletion (governance mode)."
  type        = number
  default     = 35
}
variable "web_count" {
  type    = number
  default = 2
}
variable "worker_count" {
  type    = number
  default = 1
}
variable "web_cpu" {
  type    = number
  default = 1024
}
variable "web_memory" {
  type    = number
  default = 2048
}
variable "worker_cpu" {
  type    = number
  default = 2048
}
variable "worker_memory" {
  type    = number
  default = 4096
}
variable "alarm_email" {
  description = "Where alerts go (subscribe a pager to the SNS topic as well)."
  type        = string
}
variable "otel_collector_image" {
  type    = string
  default = "public.ecr.aws/aws-observability/aws-otel-collector:v0.43.3"
}

variable "mail_domain" {
  description = "Domain account emails are sent from (no-reply@...). Empty means the app's own domain."
  type        = string
  default     = ""
}
