# One image, four task definitions: web (serves, no workers), worker (jobs and housekeeping), migrate (schema owner,
# run before each rollout: docs/runbooks/deploy.md) and drill (monthly, deploy/scripts/monthly_restore_drill.py).

resource "aws_ecs_cluster" "main" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/${var.name}"
  retention_in_days = 90
  kms_key_id        = aws_kms_key.data.arn
}

locals {
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  env = [
    { name = "RL_HOSTED", value = "1" },
    { name = "RL_STORAGE", value = "s3" },
    { name = "RL_S3_BUCKET", value = aws_s3_bucket.files.bucket },
    { name = "RL_S3_SSE", value = "aws:kms" },
    { name = "RL_S3_KMS_KEY", value = aws_kms_key.data.arn },
    { name = "RL_INBOUND_DOMAIN", value = var.inbound_domain },
    { name = "RL_ALLOWED_HOSTS", value = var.domain },
    { name = "AWS_REGION", value = var.region },
    { name = "RL_ENV", value = var.env },
    { name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = "http://127.0.0.1:4318" },
    { name = "OTEL_SERVICE_NAME", value = var.name },
    { name = "RL_MAIL", value = "ses" },
    { name = "RL_MAIL_FROM", value = "Receipt Ledger <${local.mail_from_address}>" },
    { name = "RL_PUBLIC_URL", value = "https://${var.domain}" },
  ]
  secrets = [
    { name = "RL_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.app_db.arn}:url::" },
    { name = "RL_DOWNLOAD_SECRET", valueFrom = "${aws_secretsmanager_secret.app.arn}:download_secret::" },
    { name = "RL_METRICS_TOKEN", valueFrom = "${aws_secretsmanager_secret.app.arn}:metrics_token::" },
    { name = "GEMINI_API_KEY", valueFrom = aws_secretsmanager_secret.gemini.arn },
  ]
  logs = {
    logDriver = "awslogs"
    options   = { awslogs-group = aws_cloudwatch_log_group.app.name, awslogs-region = var.region }
  }
  # The root filesystem is read-only; the app writes only to its data folder and /tmp, both scratch volumes.
  mounts = [{ sourceVolume = "data", containerPath = "/data" }, { sourceVolume = "tmp", containerPath = "/tmp" }]

  collector = {
    name                   = "otel-collector"
    image                  = var.otel_collector_image
    essential              = false
    command                = ["--config=env:COLLECTOR_CONFIG"]
    readonlyRootFilesystem = true
    secrets = [{ name = "COLLECTOR_CONFIG", valueFrom = aws_ssm_parameter.collector.arn },
    { name = "RL_METRICS_TOKEN", valueFrom = "${aws_secretsmanager_secret.app.arn}:metrics_token::" }]
    logConfiguration = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "otel" }) })
  }

  web_containers = [
    {
      name                   = "web"
      image                  = local.image
      essential              = true
      command                = ["python", "-m", "receipt_ledger", "serve", "--host", "0.0.0.0", "--port", "8080"]
      portMappings           = [{ containerPort = 8080, protocol = "tcp" }]
      environment            = concat(local.env, [{ name = "RL_NO_WORKERS", value = "1" }])
      secrets                = local.secrets
      readonlyRootFilesystem = true
      mountPoints            = local.mounts
      user                   = "10001"
      stopTimeout            = 30
      logConfiguration       = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "web" }) })
    },
    local.collector,
  ]
  worker_containers = [
    {
      name                   = "worker"
      image                  = local.image
      essential              = true
      command                = ["python", "-m", "receipt_ledger", "worker", "--metrics-port", "9100"]
      environment            = concat(local.env, [{ name = "RL_WORKER_STOP_SECONDS", value = "100" }])
      secrets                = local.secrets
      readonlyRootFilesystem = true
      mountPoints            = local.mounts
      user                   = "10001"
      stopTimeout            = 120
      logConfiguration       = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "worker" }) })
    },
    local.collector,
  ]
  migrate_containers = [{
    name                   = "migrate"
    image                  = local.image
    essential              = true
    command                = ["python", "-m", "receipt_ledger", "migrate", "--app-role", "rl_app"]
    environment            = local.env
    secrets                = [{ name = "RL_DATABASE_URL", valueFrom = "${aws_secretsmanager_secret.owner_db.arn}:url::" }]
    readonlyRootFilesystem = true
    mountPoints            = local.mounts
    user                   = "10001"
    logConfiguration       = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "migrate" }) })
  }]
  drill_containers = [{
    name      = "drill"
    image     = local.image
    essential = true
    command   = ["python", "deploy/scripts/monthly_restore_drill.py"]
    environment = concat(local.env, [
      { name = "RL_DRILL_SOURCE_DB", value = aws_db_instance.main.identifier },
      { name = "RL_DRILL_SUBNET_GROUP", value = aws_db_subnet_group.main.name },
      { name = "RL_DRILL_SECURITY_GROUP", value = aws_security_group.db.id },
      { name = "RL_DRILL_OWNER_SECRET_ID", value = aws_secretsmanager_secret.owner_db.arn },
    ])
    readonlyRootFilesystem = true
    mountPoints            = local.mounts
    user                   = "10001"
    logConfiguration       = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "drill" }) })
  }]
}

resource "aws_ecs_task_definition" "web" {
  family                   = "${var.name}-web"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.web_cpu
  memory                   = var.web_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  container_definitions    = jsonencode(local.web_containers)
  volume { name = "data" }
  volume { name = "tmp" }
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
}

resource "aws_ecs_task_definition" "worker" {
  family                   = "${var.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.worker_cpu
  memory                   = var.worker_memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  container_definitions    = jsonencode(local.worker_containers)
  volume { name = "data" }
  volume { name = "tmp" }
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
}

resource "aws_ecs_task_definition" "migrate" {
  family                   = "${var.name}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  container_definitions    = jsonencode(local.migrate_containers)
  volume { name = "data" }
  volume { name = "tmp" }
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
}

resource "aws_ecs_task_definition" "drill" {
  family                   = "${var.name}-drill"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.drill.arn
  container_definitions    = jsonencode(local.drill_containers)
  volume { name = "data" }
  volume { name = "tmp" }
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
}

resource "aws_ecs_service" "web" {
  name                               = "web"
  cluster                            = aws_ecs_cluster.main.id
  task_definition                    = aws_ecs_task_definition.web.arn
  desired_count                      = var.web_count
  launch_type                        = "FARGATE"
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  health_check_grace_period_seconds  = 30
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.web.arn
    container_name   = "web"
    container_port   = 8080
  }
  depends_on = [aws_lb_listener.https]
}

resource "aws_ecs_service" "worker" {
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.worker_count
  launch_type     = "FARGATE"
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
}

resource "aws_appautoscaling_target" "web" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.web.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = var.web_count
  max_capacity       = var.web_count * 4
}

resource "aws_appautoscaling_policy" "web_cpu" {
  name               = "${var.name}-web-cpu"
  service_namespace  = aws_appautoscaling_target.web.service_namespace
  resource_id        = aws_appautoscaling_target.web.resource_id
  scalable_dimension = aws_appautoscaling_target.web.scalable_dimension
  policy_type        = "TargetTrackingScaling"
  target_tracking_scaling_policy_configuration {
    target_value = 60
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}
