data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Pulls the image and reads the secrets the task definitions name; nothing else.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "execution" {
  statement {
    actions = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.app_db.arn, aws_secretsmanager_secret.owner_db.arn,
    aws_secretsmanager_secret.app.arn, aws_secretsmanager_secret.gemini.arn]
  }
  statement {
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.data.arn]
  }
}

resource "aws_iam_role_policy" "execution" {
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.execution.json
}

# The running app: its own bucket, metrics and traces.
resource "aws_iam_role" "app" {
  name               = "${var.name}-app"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "app" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${aws_s3_bucket.files.arn}/*"]
  }
  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.files.arn]
  }
  statement {
    actions   = ["kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey"]
    resources = [aws_kms_key.data.arn]
  }
  statement {
    actions   = ["aps:RemoteWrite"]
    resources = [aws_prometheus_workspace.main.arn]
  }
  statement {
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
  # account emails (confirm address, reset password, invitations), only from the app's own sender identity
  statement {
    actions   = ["ses:SendEmail"]
    resources = [aws_sesv2_email_identity.mail.arn]
    condition {
      test     = "StringEquals"
      variable = "ses:FromAddress"
      values   = [local.mail_from_address]
    }
  }
}

resource "aws_iam_role_policy" "app" {
  role   = aws_iam_role.app.id
  policy = data.aws_iam_policy_document.app.json
}

# The monthly restore drill: restore to a throwaway instance, read the bucket, report, delete.
resource "aws_iam_role" "drill" {
  name               = "${var.name}-drill"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

data "aws_iam_policy_document" "drill" {
  statement {
    actions = ["rds:RestoreDBInstanceToPointInTime", "rds:AddTagsToResource"]
    resources = [aws_db_instance.main.arn, aws_db_subnet_group.main.arn,
    "arn:aws:rds:${var.region}:${data.aws_caller_identity.me.account_id}:db:${var.name}-drill-*"]
  }
  statement {
    actions   = ["rds:DescribeDBInstances"]
    resources = ["*"]
  }
  statement {
    actions   = ["rds:DeleteDBInstance"]
    resources = ["arn:aws:rds:${var.region}:${data.aws_caller_identity.me.account_id}:db:${var.name}-drill-*"]
  }
  statement {
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.owner_db.arn]
  }
  statement {
    actions   = ["s3:GetObject", "s3:ListBucket"]
    resources = [aws_s3_bucket.files.arn, "${aws_s3_bucket.files.arn}/*"]
  }
  statement {
    actions   = ["kms:Decrypt", "kms:CreateGrant", "kms:DescribeKey"]
    resources = [aws_kms_key.data.arn]
  }
  statement {
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["ReceiptLedger"]
    }
  }
}

resource "aws_iam_role_policy" "drill" {
  role   = aws_iam_role.drill.id
  policy = data.aws_iam_policy_document.drill.json
}
