# Cost guard. Google Cloud has no hard spending cap: the budget only sends
# notifications. With kill_switch = "live", a function unlinks billing from
# the project when the budget is exceeded, which stops every service in it
# (including the free tier). Notifications arrive with a delay, so a small
# overshoot is still possible. Use a project that holds nothing else.

resource "google_pubsub_topic" "budget" {
  name       = "budget-alerts"
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic_iam_member" "budget_publisher" {
  topic  = google_pubsub_topic.budget.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:billing-budget-alert@system.gserviceaccount.com"
}

resource "google_billing_budget" "project" {
  billing_account = var.billing_account
  display_name    = "agent-interlock (${var.project_id})"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }
  amount {
    specified_amount {
      # No currency_code: the budget uses the billing account's currency.
      units = tostring(var.budget_amount)
    }
  }
  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
  }
  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "FORECASTED_SPEND"
  }
  all_updates_rule {
    pubsub_topic                     = google_pubsub_topic.budget.id
    schema_version                   = "1.0"
    monitoring_notification_channels = [google_monitoring_notification_channel.email.id]
  }
  depends_on = [google_project_service.apis]
}

# ------------------------------------------------------------ kill switch

locals {
  kill_switch_on = var.kill_switch != "off"
}

resource "google_service_account" "kill_switch" {
  count        = local.kill_switch_on ? 1 : 0
  account_id   = "budget-kill-switch"
  display_name = "Unlinks billing when the budget is exceeded"
}

# Narrower than the Billing Account Administrator role the official guide
# grants: Project Billing Manager on this project may unlink its billing
# account, and nothing on the billing account itself.
resource "google_project_iam_member" "kill_switch_billing" {
  count   = local.kill_switch_on ? 1 : 0
  project = var.project_id
  role    = "roles/billing.projectManager"
  member  = google_service_account.kill_switch[0].member
}

resource "google_project_iam_member" "kill_switch_events" {
  count   = local.kill_switch_on ? 1 : 0
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = google_service_account.kill_switch[0].member
}

resource "google_project_iam_member" "kill_switch_logs" {
  count   = local.kill_switch_on ? 1 : 0
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = google_service_account.kill_switch[0].member
}

data "archive_file" "kill_switch" {
  type        = "zip"
  source_dir  = "${path.module}/kill_switch"
  output_path = "${path.module}/.build/kill_switch.zip"
}

resource "google_storage_bucket" "functions" {
  count                       = local.kill_switch_on ? 1 : 0
  name                        = "${var.project_id}-functions-src"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true
}

resource "google_storage_bucket_object" "kill_switch" {
  count  = local.kill_switch_on ? 1 : 0
  name   = "kill_switch-${data.archive_file.kill_switch.output_md5}.zip"
  bucket = google_storage_bucket.functions[0].name
  source = data.archive_file.kill_switch.output_path
}

resource "google_cloudfunctions2_function" "kill_switch" {
  count    = local.kill_switch_on ? 1 : 0
  name     = "budget-kill-switch"
  location = var.region

  build_config {
    runtime     = "python313"
    entry_point = "stop_billing"
    source {
      storage_source {
        bucket = google_storage_bucket.functions[0].name
        object = google_storage_bucket_object.kill_switch[0].name
      }
    }
  }

  service_config {
    max_instance_count    = 1
    available_memory      = "256M"
    timeout_seconds       = 60
    ingress_settings      = "ALLOW_INTERNAL_ONLY"
    service_account_email = google_service_account.kill_switch[0].email
    environment_variables = {
      MODE = var.kill_switch # simulate | live
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.budget.id
    retry_policy          = "RETRY_POLICY_RETRY"
    service_account_email = google_service_account.kill_switch[0].email
  }

  depends_on = [
    google_project_iam_member.kill_switch_events,
    google_project_iam_member.kill_switch_logs,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "kill_switch_invoker" {
  count    = local.kill_switch_on ? 1 : 0
  name     = google_cloudfunctions2_function.kill_switch[0].service_config[0].service
  location = var.region
  role     = "roles/run.invoker"
  member   = google_service_account.kill_switch[0].member
}
