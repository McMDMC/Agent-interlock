variable "project_id" {
  description = "GCP project to deploy into. Use a project of its own: the kill switch unlinks billing from the whole project."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Artifact Registry and Firestore."
  type        = string
  default     = "europe-west1"
}

variable "billing_account" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX) the budget is created on."
  type        = string
}

variable "alert_email" {
  description = "Where E-stop, lockout and budget alerts go."
  type        = string
}

variable "github_repository" {
  description = "owner/repo allowed to deploy through Workload Identity Federation."
  type        = string
  default     = "McMDMC/Agent-interlock"
}

variable "github_ref" {
  description = "Only workflow runs on this ref may deploy."
  type        = string
  default     = "refs/heads/main"
}

variable "image" {
  description = "Full image reference to run. Empty: create everything except the Cloud Run service (first apply, before the deploy workflow has pushed an image)."
  type        = string
  default     = ""
}

variable "invokers" {
  description = "Principals allowed to call the gateway, e.g. [\"user:you@example.com\"]. Never allUsers."
  type        = list(string)
  default     = []
  validation {
    condition     = !contains(var.invokers, "allUsers") && !contains(var.invokers, "allAuthenticatedUsers")
    error_message = "The gateway stays private: no allUsers or allAuthenticatedUsers."
  }
}

variable "budget_amount" {
  description = "Monthly budget for this project, in the billing account's currency. Alerts at 50, 90 and 100 percent."
  type        = number
  default     = 1
}

variable "kill_switch" {
  description = "off: alerts only. simulate: the function logs what it would do. live: unlink billing from the project when the budget is exceeded (stops every service in it)."
  type        = string
  default     = "simulate"
  validation {
    condition     = contains(["off", "simulate", "live"], var.kill_switch)
    error_message = "kill_switch must be off, simulate or live."
  }
}
