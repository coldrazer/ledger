# Generated secrets live in Secrets Manager and reach tasks as `secrets`, never as plain environment variables.
# The Gemini key is created empty: put its value in by hand (docs/runbooks/secrets.md).

resource "random_password" "app_db" {
  length  = 40
  special = false
}

resource "random_password" "owner_db" {
  length  = 40
  special = false
}

resource "random_password" "download" {
  length  = 64
  special = false
}

resource "random_password" "metrics" {
  length  = 48
  special = false
}

locals {
  db_host = aws_db_instance.main.address
  app_db = {
    username = "rl_app", password = random_password.app_db.result, dbname = "receipt_ledger", host = local.db_host,
    port     = 5432
    url      = "postgresql://rl_app:${random_password.app_db.result}@${local.db_host}:5432/receipt_ledger?sslmode=require"
  }
  owner_db = {
    username = "rl_owner", password = random_password.owner_db.result, dbname = "receipt_ledger", host = local.db_host,
    port     = 5432
    url      = "postgresql://rl_owner:${random_password.owner_db.result}@${local.db_host}:5432/receipt_ledger?sslmode=require"
  }
}

resource "aws_secretsmanager_secret" "app_db" {
  name       = "${var.name}/db/app"
  kms_key_id = aws_kms_key.data.arn
}

resource "aws_secretsmanager_secret_version" "app_db" {
  secret_id     = aws_secretsmanager_secret.app_db.id
  secret_string = jsonencode(local.app_db)
}

resource "aws_secretsmanager_secret" "owner_db" {
  name       = "${var.name}/db/owner"
  kms_key_id = aws_kms_key.data.arn
}

resource "aws_secretsmanager_secret_version" "owner_db" {
  secret_id     = aws_secretsmanager_secret.owner_db.id
  secret_string = jsonencode(local.owner_db)
}

resource "aws_secretsmanager_secret" "app" {
  name       = "${var.name}/app"
  kms_key_id = aws_kms_key.data.arn
}

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    download_secret = random_password.download.result
    metrics_token   = random_password.metrics.result
  })
}

resource "aws_secretsmanager_secret" "gemini" {
  name       = "${var.name}/gemini"
  kms_key_id = aws_kms_key.data.arn
}
