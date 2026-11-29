# Metrics to Amazon Managed Service for Prometheus, with the SLO and alert rules from
# deploy/observability/alerts.yml; traces to X-Ray. A collector sidecar in each task scrapes the app on 127.0.0.1
# (web :8080/metrics with the metrics token, worker :9100) and receives OTLP spans on 127.0.0.1:4318.

resource "aws_prometheus_workspace" "main" {
  alias = var.name
}

resource "aws_prometheus_rule_group_namespace" "slo" {
  name         = "receipt-ledger-slo"
  workspace_id = aws_prometheus_workspace.main.id
  data         = file("${path.module}/../observability/alerts.yml")
}

resource "aws_sns_topic" "alerts" {
  name              = "${var.name}-alerts"
  kms_master_key_id = "alias/aws/sns"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_prometheus_alert_manager_definition" "main" {
  workspace_id = aws_prometheus_workspace.main.id
  definition   = <<-YAML
    alertmanager_config: |
      route:
        receiver: sns
        group_by: [alertname, org_id]
        repeat_interval: 4h
      receivers:
        - name: sns
          sns_configs:
            - topic_arn: ${aws_sns_topic.alerts.arn}
              sigv4:
                region: ${var.region}
              subject: "Receipt Ledger: {{ .CommonLabels.alertname }} ({{ .CommonLabels.severity }})"
  YAML
}

resource "aws_ssm_parameter" "collector" {
  name  = "/${var.name}/otel-collector"
  type  = "SecureString"
  value = <<-YAML
    extensions:
      sigv4auth:
        region: ${var.region}
        service: aps
    receivers:
      otlp:
        protocols:
          http:
            endpoint: 127.0.0.1:4318
      prometheus:
        config:
          scrape_configs:
            - job_name: receipt-ledger
              scrape_interval: 30s
              authorization:
                credentials: $${env:RL_METRICS_TOKEN}
              static_configs:
                - targets: ["127.0.0.1:8080", "127.0.0.1:9100"]
    processors:
      batch: {}
    exporters:
      prometheusremotewrite:
        endpoint: ${aws_prometheus_workspace.main.prometheus_endpoint}api/v1/remote_write
        auth:
          authenticator: sigv4auth
      awsxray:
        region: ${var.region}
    service:
      extensions: [sigv4auth]
      pipelines:
        metrics:
          receivers: [prometheus]
          processors: [batch]
          exporters: [prometheusremotewrite]
        traces:
          receivers: [otlp]
          processors: [batch]
          exporters: [awsxray]
  YAML
}
