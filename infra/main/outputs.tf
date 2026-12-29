output "service_url" {
  description = "Address of the bot. scripts/set_webhook.py reads it."
  value       = local.service_url
}

output "image_name" {
  description = "Push the container image under this name."
  value       = "${google_artifact_registry_repository.images.location}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}/assistant"
}
