output "load_balancer_dns" {
  description = "Point var.domain here (CNAME or alias)."
  value       = aws_lb.main.dns_name
}
output "image_repository" {
  value = aws_ecr_repository.app.repository_url
}
output "bucket" {
  value = aws_s3_bucket.files.bucket
}
output "database_endpoint" {
  value = aws_db_instance.main.address
}
output "master_password_secret" {
  description = "RDS-managed master password, for deploy/sql/bootstrap.sql only."
  value       = aws_db_instance.main.master_user_secret[0].secret_arn
}
output "migrate_task_definition" {
  description = "Run before every rollout: aws ecs run-task --task-definition <this> ..."
  value       = aws_ecs_task_definition.migrate.arn
}
output "prometheus_workspace" {
  value = aws_prometheus_workspace.main.prometheus_endpoint
}
