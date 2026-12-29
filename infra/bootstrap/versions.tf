terraform {
  required_version = ">= 1.17"

  # The state stays on your computer, because this module creates the bucket for the other one.
  # infra/README.md says how to keep it in the bucket too.

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
}

provider "google" {
  region = var.region
}
