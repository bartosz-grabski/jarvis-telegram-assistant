output "assistant_email" {
  description = "Share the Drive folder with this address as Editor."
  value       = google_service_account.assistant.email
}

output "state_bucket" {
  value = google_storage_bucket.state.name
}
