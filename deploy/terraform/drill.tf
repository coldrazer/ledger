# The monthly restore drill (spec item 99): 06:00 UTC on the 1st, a one-off ECS task runs
# deploy/scripts/monthly_restore_drill.py, which restores the database to ten minutes earlier on a throwaway instance,
# checks it with `rl restore-drill`, reports ReceiptLedger/RestoreDrillSuccess and deletes the instance.

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = "${var.name}-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    actions   = ["ecs:RunTask"]
    resources = ["${aws_ecs_task_definition.drill.arn_without_revision}:*"]
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.execution.arn, aws_iam_role.drill.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

resource "aws_scheduler_schedule" "restore_drill" {
  name                = "${var.name}-restore-drill"
  schedule_expression = "cron(0 6 1 * ? *)"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_ecs_cluster.main.arn
    role_arn = aws_iam_role.scheduler.arn
    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.drill.arn
      launch_type         = "FARGATE"
      network_configuration {
        subnets          = aws_subnet.private[*].id
        security_groups  = [aws_security_group.drill.id]
        assign_public_ip = false
      }
    }
    retry_policy {
      maximum_retry_attempts = 1
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "restore_drill" {
  alarm_name          = "${var.name}-restore-drill-failed"
  alarm_description   = "The monthly restore drill failed. Runbook: docs/runbooks/restore.md"
  namespace           = "ReceiptLedger"
  metric_name         = "RestoreDrillSuccess"
  statistic           = "Minimum"
  period              = 86400
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm.actions
}
