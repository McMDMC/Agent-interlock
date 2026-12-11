terraform {
  required_version = ">= 1.9"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  # The Budget API bills its quota to a project; with user credentials
  # (gcloud auth application-default login) that has to be set explicitly.
  user_project_override = true
  billing_project       = var.project_id
}
