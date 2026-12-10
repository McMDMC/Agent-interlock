locals {
  services = [
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudbuild.googleapis.com", # builds the kill-switch function from source
    "cloudfunctions.googleapis.com",
    "eventarc.googleapis.com",
    "firestore.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "sts.googleapis.com",
  ]
  registry = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

data "google_project" "this" {}

resource "google_project_service" "apis" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

# --------------------------------------------------------------- images

resource "google_artifact_registry_repository" "images" {
  repository_id = "agent-interlock"
  location      = var.region
  format        = "DOCKER"
  description   = "Gateway image; the cleanup policy keeps storage small."

  cleanup_policy_dry_run = false
  cleanup_policies {
    id     = "keep-last-two"
    action = "KEEP"
    most_recent_versions {
      keep_count = 2
    }
  }
  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      tag_state  = "ANY"
      older_than = "1d"
    }
  }
  depends_on = [google_project_service.apis]
}

# ---------------------------------------------------- latches and policy

resource "google_firestore_database" "latches" {
  name        = "(default)" # the free quota applies to the default database only
  location_id = var.region
  type        = "FIRESTORE_NATIVE"
  depends_on  = [google_project_service.apis]
}

resource "google_secret_manager_secret" "policy" {
  secret_id = "robot-cell-policy"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "policy" {
  secret      = google_secret_manager_secret.policy.id
  secret_data = file("${path.module}/../../policies/robot_cell.toml")
}
