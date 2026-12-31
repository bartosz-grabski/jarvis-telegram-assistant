resource "google_cloud_run_v2_service" "bot" {
  count = local.deployed ? 1 : 0

  name     = local.service_name
  location = var.region

  # Public, because Telegram can't send Google tokens. The app checks every request itself.
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true

  # It holds no data, so replacing it is safe.
  deletion_protection = false

  template {
    service_account = data.google_service_account.assistant.email
    timeout         = "330s"

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = var.image

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi" # A chat that read and edited a sheet passed 512 MiB.
        }
        startup_cpu_boost = true

        # Bills CPU only during requests. Without this line it is billed all month,
        # because /tick keeps an instance alive.
        cpu_idle = true
      }

      dynamic "env" {
        for_each = merge({
          OWNER_ID      = tostring(var.owner_id)
          FOLDER_ID     = var.folder_id
          PROJECT_ID    = var.project_id
          REGION        = var.region
          QUEUE         = google_cloud_tasks_queue.runs.name
          SERVICE_URL   = local.service_url
          INVOKER_EMAIL = google_service_account.invoker.email

          OWNER_NAME        = var.owner_name
          TIME_ZONE         = var.time_zone
          DECIMAL_SEPARATOR = var.decimal_separator

          CALENDAR_IDS    = jsonencode(var.calendar_ids)
          ASSISTANT_EMAIL = data.google_service_account.assistant.email
          }, local.instructions == "" ? {} : {
          INSTRUCTIONS = local.instructions
        }, { for name, value in var.limits : "LIMIT_${upper(name)}" => tostring(value) })
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
    }
  }

  lifecycle {
    precondition {
      # Cloud Run allows 32 KB in one variable. 40,000 base64 letters are 30,000 bytes.
      condition     = length(local.instructions) <= 20000 && length(base64encode(local.instructions)) <= 40000
      error_message = "The file in instructions_file must have at most 20,000 characters and 30,000 bytes."
    }
  }

  depends_on = [
    google_firestore_database.default,
    google_project_iam_member.firestore,
    google_secret_manager_secret_iam_member.read,
  ]
}

resource "google_cloud_scheduler_job" "tick" {
  count = local.deployed ? 1 : 0

  name             = "tick"
  description      = "Sends due reminders and looks for stuck runs"
  schedule         = "* * * * *"
  time_zone        = "Etc/UTC"
  attempt_deadline = "60s"

  # No retries, which is the default: the next minute is the retry.

  http_target {
    http_method = "POST"
    uri         = "${local.service_url}/tick"

    oidc_token {
      service_account_email = google_service_account.invoker.email
      audience              = local.service_url
    }
  }

  depends_on = [google_cloud_run_v2_service.bot]
}
