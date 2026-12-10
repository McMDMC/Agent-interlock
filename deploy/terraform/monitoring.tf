# The gateway writes its audit chain to stdout (--audit=-), so every record
# is a structured Cloud Logging entry. Log-based metrics count the records
# an operator has to know about; alert policies mail them.

locals {
  gateway_logs = "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"robot-cell-mcp\""
  counters = {
    # latched here, or latched elsewhere and blocking a call here
    estop   = { filter = "(jsonPayload.kind=\"estop\" OR jsonPayload.rule=\"estop\")", what = "E-stop" }
    lockout = { filter = "jsonPayload.kind=\"lockout\"", what = "Agent locked out" }
    blocked = { filter = "jsonPayload.kind=\"decision\" AND jsonPayload.verdict!=\"allow\"", what = "Tool call blocked" }
    fault   = { filter = "jsonPayload.kind=\"tool_fault\"", what = "Tool fault (no checked answer)" }
  }
  alert_on = ["estop", "lockout", "fault"]
}

resource "google_logging_metric" "interlock" {
  for_each = local.counters
  name     = "interlock/${each.key}"
  filter   = "${local.gateway_logs} AND ${each.value.filter}"
  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "agent-interlock: ${each.value.what}"
  }
  depends_on = [google_project_service.apis]
}

resource "google_monitoring_notification_channel" "email" {
  display_name = "agent-interlock operator"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
  depends_on = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "interlock" {
  for_each     = toset(local.alert_on)
  display_name = "agent-interlock: ${local.counters[each.key].what}"
  combiner     = "OR"
  conditions {
    display_name = local.counters[each.key].what
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.interlock[each.key].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  documentation {
    mime_type = "text/markdown"
    content   = <<-EOT
      The interlock recorded "${local.counters[each.key].what}".
      Check `interlock status --state firestore://agent-interlock/robot-cell`,
      find the cause in Logs Explorer (filter: `${local.counters[each.key].filter}`),
      and clear the latch only as a named operator (docs/operations.md).
    EOT
  }
  notification_channels = [google_monitoring_notification_channel.email.id]
}

resource "google_monitoring_dashboard" "interlock" {
  dashboard_json = jsonencode({
    displayName = "agent-interlock"
    mosaicLayout = {
      columns = 12
      tiles = [for i, k in keys(local.counters) : {
        xPos   = (i % 2) * 6
        yPos   = floor(i / 2) * 4
        width  = 6
        height = 4
        widget = {
          title = local.counters[k].what
          xyChart = {
            dataSets = [{
              plotType = "STACKED_BAR"
              timeSeriesQuery = {
                timeSeriesFilter = {
                  filter = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.interlock[k].name}\" AND resource.type=\"cloud_run_revision\""
                  aggregation = {
                    alignmentPeriod  = "60s"
                    perSeriesAligner = "ALIGN_SUM"
                  }
                }
              }
            }]
          }
        }
      }]
    }
  })
}
