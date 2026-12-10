output "registry" {
  description = "Push images here (the deploy workflow does)."
  value       = local.registry
}

output "service_url" {
  description = "Gateway endpoint; clients call <url>/mcp with an identity token."
  value       = var.image == "" ? null : google_cloud_run_v2_service.gateway[0].uri
}

output "github_variables" {
  description = "Set these as repository variables (Settings > Secrets and variables > Actions > Variables). None of them is a secret."
  value = {
    GCP_PROJECT      = var.project_id
    GCP_REGION       = var.region
    GCP_WIF_PROVIDER = google_iam_workload_identity_pool_provider.github.name
    GCP_DEPLOY_SA    = google_service_account.deployer.email
  }
}
