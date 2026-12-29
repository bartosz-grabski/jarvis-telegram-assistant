variable "project_id" {
  description = "ID of the new Google project. Must be unique across Google Cloud and can't be changed later."
  type        = string
}

variable "billing_account" {
  description = "Billing account ID, in the form XXXXXX-XXXXXX-XXXXXX."
  type        = string
}

variable "owner_email" {
  description = "Google account allowed to act as the assistant for local tests."
  type        = string
}

variable "region" {
  description = "Region for the state bucket and the drive-user-token secret, such as europe-west1. Can't be changed later."
  type        = string
}
