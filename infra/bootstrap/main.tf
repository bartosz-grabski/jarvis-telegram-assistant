# Everything that has to exist before infra/main can run, plus what the
# Drive access test needs.

resource "google_project" "assistant" {
  name                = "jarvis-bot"
  project_id          = var.project_id
  billing_account     = var.billing_account
  auto_create_network = false
  deletion_policy     = "PREVENT"
}

resource "google_project_service" "enabled" {
  for_each = toset([
    "drive.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "secretmanager.googleapis.com",
    "sheets.googleapis.com",
    "storage.googleapis.com",
  ])

  project            = google_project.assistant.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_storage_bucket" "state" {
  name                        = "${var.project_id}-tfstate"
  project                     = google_project.assistant.project_id
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  versioning {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.enabled]
}

# The identity the bot runs as. It has no roles on the project.
resource "google_service_account" "assistant" {
  project      = google_project.assistant.project_id
  account_id   = "assistant"
  display_name = "Jarvis Bot"

  depends_on = [google_project_service.enabled]
}

# Lets the owner test Drive access as the assistant without a key file.
resource "google_service_account_iam_member" "owner_can_impersonate" {
  service_account_id = google_service_account.assistant.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "user:${var.owner_email}"
}

# Empty on purpose. scripts/authorize_drive.py adds the value.
resource "google_secret_manager_secret" "drive_user_token" {
  project   = google_project.assistant.project_id
  secret_id = "drive-user-token"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.enabled]
}
