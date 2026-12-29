resource "google_monitoring_notification_channel" "email" {
  display_name = "Jarvis Bot alerts"
  type         = "email"
  labels       = { email_address = var.alert_email }

  depends_on = [google_project_service.enabled]
}

locals {
  # In the links below, a space must be %20: urlencode() writes "+", which stays a plus there.
  logs_url = "https://console.cloud.google.com/logs/query"

  # Every error belongs to exactly one of these, because each kind keeps its reason in another
  # field, and an email can only show fields that its policy names. "other" is what is left, so
  # that no error goes unnoticed. Failed requests are left to the "requests failing" alert.
  service_logs = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${local.service_name}\""
  error_alerts = {
    app = {
      name    = "error logged"
      filter  = "severity>=ERROR AND ${local.service_logs} AND jsonPayload.logger:*"
      labels  = { reason = "EXTRACT(jsonPayload.summary)" }
      subject = "Jarvis error: $${log.extracted_label.reason}"
      content = <<-EOT
        **$${log.extracted_label.reason}**

        Jarvis logged this himself. The file and line, if any, are where it happened in `src/assistant/`. "null" means that an older version, which does not send the reason, is running: open the logs.
      EOT
    }
    platform = {
      name    = "Cloud Run problem"
      filter  = "severity>=ERROR AND ${local.service_logs} AND textPayload:*"
      labels  = { reason = "EXTRACT(textPayload)" }
      subject = "Jarvis, Cloud Run problem: $${log.extracted_label.reason}"
      content = <<-EOT
        **$${log.extracted_label.reason}**

        Google Cloud Run reported this about the service, so a request may have been cut off.
      EOT
    }
    scheduler = {
      name    = "every-minute job failed"
      filter  = "severity>=ERROR AND resource.type=\"cloud_scheduler_job\""
      labels  = { reason = "EXTRACT(jsonPayload.debugInfo)" }
      subject = "Jarvis, every-minute job failed: $${log.extracted_label.reason}"
      content = <<-EOT
        **$${log.extracted_label.reason}**

        Reminders and sheet checks were not handled in that minute. The job tries again every minute, and another email follows if it keeps failing for about 10 minutes. If Jarvis logged why, that is in a separate email.
      EOT
    }
    other = {
      name = "error in the Google project"
      filter = join(" AND ", [
        "severity>=ERROR",
        "NOT (${local.service_logs} AND (jsonPayload.logger:* OR textPayload:*))",
        "NOT resource.type=\"cloud_scheduler_job\"",
        "NOT (${local.service_logs} AND log_id(\"run.googleapis.com/requests\"))",
      ])
      labels = {
        source = "EXTRACT(resource.type)"
        action = "EXTRACT(protoPayload.methodName)"
        reason = "EXTRACT(protoPayload.status.message)"
      }
      subject = "Jarvis project error: $${log.extracted_label.source} $${log.extracted_label.action}"
      content = <<-EOT
        **$${log.extracted_label.reason}**

        - Source: $${log.extracted_label.source}
        - Action: $${log.extracted_label.action}

        This was logged by Google Cloud, often during a deployment. "null" means that the log has no such field.
      EOT
    }
  }
}

# One error is enough for an email. The same reason sends at most one every 15 minutes, and Google
# sends at most 20 a day for each of these, so a reason must not hold IDs or times.
resource "google_monitoring_alert_policy" "error_logs" {
  for_each = local.error_alerts

  display_name          = "Jarvis Bot: ${each.value.name}"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = each.value.name
    condition_matched_log {
      filter           = each.value.filter
      label_extractors = each.value.labels
    }
  }

  documentation {
    subject   = each.value.subject
    content   = each.value.content
    mime_type = "text/markdown"
    links {
      display_name = "Open these logs"
      url          = "${local.logs_url};query=${replace(urlencode(each.value.filter), "+", "%20")};duration=PT6H?project=${var.project_id}"
    }
  }

  alert_strategy {
    auto_close = "1800s"
    notification_rate_limit {
      period = "900s"
    }
  }
}

moved {
  from = google_monitoring_alert_policy.error_logs
  to   = google_monitoring_alert_policy.error_logs["app"]
}

resource "google_monitoring_alert_policy" "server_errors" {
  display_name          = "Jarvis Bot: requests failing"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = "Cloud Run returned 5xx"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_revision\"",
        "resource.labels.service_name = \"${local.service_name}\"",
        "metric.type = \"run.googleapis.com/request_count\"",
        "metric.labels.response_code_class = \"5xx\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  documentation {
    subject   = "Jarvis: requests to him failed (5xx)"
    content   = "At least one request in the last 5 minutes ended with a server error, so a message, button or reminder may not have been handled. If Jarvis logged why, that is in a separate email. If there is none, he probably timed out or could not start."
    mime_type = "text/markdown"
    links {
      display_name = "Open the failed requests"
      url          = "${local.logs_url};query=${replace(urlencode("${local.service_logs} AND httpRequest.status>=500"), "+", "%20")};duration=PT6H?project=${var.project_id}"
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }
}

resource "google_logging_metric" "tick_success" {
  name = "tick_success"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${local.service_name}\"",
    "log_id(\"run.googleapis.com/requests\")",
    "httpRequest.requestUrl=~\"/tick$\"",
    "httpRequest.status>=200",
    "httpRequest.status<300",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.enabled]
}

# "or vector(0)" makes missing data count as zero, so a complete outage also alerts.
# Five quiet minutes, lasting five more, make the ten.
resource "google_monitoring_alert_policy" "tick_stopped" {
  count = local.deployed ? 1 : 0

  display_name          = "Jarvis Bot: reminders stopped"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.email.id]

  conditions {
    display_name = "No successful /tick for 10 minutes"
    condition_prometheus_query_language {
      query = join(" ", [
        "(sum(increase(logging_googleapis_com:user_${google_logging_metric.tick_success.name}",
        "{monitored_resource=\"cloud_run_revision\"}[5m])) or vector(0)) < 1",
      ])
      duration            = "300s"
      evaluation_interval = "60s"

      # The metric has no data until the first /tick.
      disable_metric_validation = true
    }
  }

  documentation {
    subject   = "Jarvis: reminders stopped"
    content   = "The every-minute job has not succeeded for about 10 minutes, so reminders and sheet checks are not being sent. Either Jarvis is failing or the Cloud Scheduler job is paused or refused."
    mime_type = "text/markdown"
    links {
      display_name = "Open the /tick requests"
      url          = "${local.logs_url};query=${replace(urlencode("${local.service_logs} AND httpRequest.requestUrl=~\"/tick$\""), "+", "%20")};duration=PT1H?project=${var.project_id}"
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  depends_on = [google_cloud_scheduler_job.tick]
}

resource "google_billing_budget" "monthly" {
  provider = google.budgets

  billing_account = var.billing_account
  display_name    = "Jarvis Bot"

  budget_filter {
    projects = ["projects/${data.google_project.assistant.number}"]
  }

  amount {
    specified_amount {
      units = tostring(var.monthly_budget)
    }
  }

  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1]
    content {
      threshold_percent = threshold_rules.value
    }
  }

  all_updates_rule {
    monitoring_notification_channels = [google_monitoring_notification_channel.email.id]
  }

  depends_on = [google_project_service.enabled]
}
