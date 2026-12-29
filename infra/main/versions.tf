terraform {
  required_version = ">= 1.17"

  # infra/bootstrap creates the bucket, and scripts/deploy.py passes its name to `init`.
  backend "gcs" {
    prefix = "main"
  }

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

# The Budgets API refuses personal sign-ins unless the request names a project to bill.
provider "google" {
  alias                 = "budgets"
  billing_project       = var.project_id
  user_project_override = true
}
