data "google_project" "assistant" {
  project_id = var.project_id
}

data "google_service_account" "assistant" {
  account_id = "assistant"
}

data "google_secret_manager_secret" "drive_user_token" {
  secret_id = "drive-user-token"
}

locals {
  service_name = "jarvis-bot"

  # Cloud Run's fixed address. Building it here lets the service know its own
  # address, which it expects as the audience of Google tokens.
  service_url = "https://${local.service_name}-${data.google_project.assistant.number}.${var.region}.run.app"

  instructions = var.instructions_file == "" ? "" : file("${path.module}/../../${var.instructions_file}")

  deployed = var.image != ""

  # Environment variable => secret. The names must match src/assistant/config.py.
  secret_env = merge(
    { for env, secret in google_secret_manager_secret.app : env => secret.secret_id },
    var.file_creation_enabled ? {
      DRIVE_USER_TOKEN = data.google_secret_manager_secret.drive_user_token.secret_id
    } : {},
  )
}

# Drive, Sheets, IAM and Secret Manager are enabled by infra/bootstrap.
resource "google_project_service" "enabled" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "calendar-json.googleapis.com",
    "cloudscheduler.googleapis.com",
    "cloudtasks.googleapis.com",
    "firestore.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
  ])

  service            = each.value
  disable_on_destroy = false
}

# Google gives the default Compute account the Editor role. Nothing here uses it.
resource "google_project_default_service_accounts" "no_editor" {
  project        = var.project_id
  action         = "DEPRIVILEGE"
  restore_policy = "NONE"

  depends_on = [google_project_service.enabled]
}

resource "google_artifact_registry_repository" "images" {
  repository_id = local.service_name
  location      = var.region
  format        = "DOCKER"

  depends_on = [google_project_service.enabled]
}

resource "google_firestore_database" "default" {
  name                    = "(default)"
  location_id             = var.region
  type                    = "FIRESTORE_NATIVE"
  delete_protection_state = "DELETE_PROTECTION_ENABLED"

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.enabled]
}

# Empty on purpose. scripts/push_secrets.py adds the values.
resource "google_secret_manager_secret" "app" {
  for_each = {
    TELEGRAM_TOKEN    = "telegram-token"
    WEBHOOK_SECRET    = "webhook-secret"
    ANTHROPIC_API_KEY = "anthropic-api-key"
  }

  secret_id = each.value

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
}

# Cloud Tasks and Cloud Scheduler call the service as this account.
resource "google_service_account" "invoker" {
  account_id   = "invoker"
  display_name = "Calls /run and /tick"
}

resource "google_cloud_tasks_queue" "runs" {
  name     = "runs"
  location = var.region

  rate_limits {
    max_concurrent_dispatches = 1
  }

  # Only runs that never started are retried: /run returns 200 once it has claimed one.
  retry_config {
    # About a quarter of an hour, because Telegram won't send a lost message again.
    max_attempts = 20
    min_backoff  = "5s"
    max_backoff  = "60s"
  }

  depends_on = [google_project_service.enabled]
}
