# The gateway is the ingress container; the MCP robot server is a sidecar
# that listens on 127.0.0.1:8081 only. Every call reaches it through the
# interlock or not at all.

resource "google_service_account" "gateway" {
  account_id   = "interlock-gateway"
  display_name = "agent-interlock gateway (Cloud Run runtime)"
}

resource "google_project_iam_member" "gateway_firestore" {
  project = var.project_id
  role    = "roles/datastore.user" # read and write the latch document
  member  = google_service_account.gateway.member
}

resource "google_secret_manager_secret_iam_member" "gateway_policy" {
  secret_id = google_secret_manager_secret.policy.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.gateway.member
}

resource "google_cloud_run_v2_service" "gateway" {
  count               = var.image == "" ? 0 : 1
  name                = "robot-cell-mcp"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL" # reachable, but IAM decides who gets in
  deletion_protection = false

  template {
    service_account = google_service_account.gateway.email
    scaling {
      min_instance_count = 0 # nothing runs, nothing costs, while nobody calls
      max_instance_count = 1 # hard ceiling on cost and on concurrent E-stop domains
    }

    containers {
      name       = "gateway"
      image      = var.image
      depends_on = ["mcp-server"]
      args = [
        "--policy=/policy/robot_cell.toml",
        "--upstream=http://127.0.0.1:8081/mcp",
        "--agent=planner-01",
        "--state=firestore://agent-interlock/robot-cell",
        "--audit=-", # JSON lines on stdout -> Cloud Logging jsonPayload
      ]
      ports {
        container_port = 8080
      }
      resources {
        limits = { cpu = "1", memory = "512Mi" }
        # The latch poller runs between requests. With CPU throttled it would
        # stall, the latches would go stale and the gateway would fail closed
        # on the next request (E-stop "state backend unreachable").
        cpu_idle = false
      }
      startup_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
      }
      volume_mounts {
        name       = "policy"
        mount_path = "/policy"
      }
    }

    containers {
      name    = "mcp-server"
      image   = var.image
      command = ["python"]
      args    = ["examples/mcp_robot_server.py", "--http", "8081"]
      resources {
        limits = { cpu = "1", memory = "512Mi" }
      }
      startup_probe {
        tcp_socket {
          port = 8081
        }
      }
    }

    volumes {
      name = "policy"
      secret {
        secret = google_secret_manager_secret.policy.secret_id
        items {
          version = "latest"
          path    = "robot_cell.toml"
        }
      }
    }
  }

  lifecycle {
    # The deploy workflow rolls out new images; Terraform owns the rest.
    ignore_changes = [
      template[0].containers[0].image,
      template[0].containers[1].image,
      client,
      client_version,
    ]
  }

  depends_on = [
    google_project_iam_member.gateway_firestore,
    google_secret_manager_secret_iam_member.gateway_policy,
    google_secret_manager_secret_version.policy,
    google_firestore_database.latches,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = var.image == "" ? toset([]) : toset(var.invokers)
  name     = google_cloud_run_v2_service.gateway[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = each.value
}
