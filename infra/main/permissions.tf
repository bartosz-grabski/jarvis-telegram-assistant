# Everything the bot's own account may do. Drive access comes from sharing the folder.

resource "google_project_iam_member" "firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = data.google_service_account.assistant.member
}

resource "google_cloud_tasks_queue_iam_member" "enqueue" {
  name     = google_cloud_tasks_queue.runs.name
  location = google_cloud_tasks_queue.runs.location
  role     = "roles/cloudtasks.enqueuer"
  member   = data.google_service_account.assistant.member
}

resource "google_secret_manager_secret_iam_member" "read" {
  for_each = local.secret_env

  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = data.google_service_account.assistant.member
}

# Needed to create tasks that call the service as the invoker.
resource "google_service_account_iam_member" "use_invoker" {
  service_account_id = google_service_account.invoker.name
  role               = "roles/iam.serviceAccountUser"
  member             = data.google_service_account.assistant.member
}
