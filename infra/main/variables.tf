variable "project_id" {
  description = "ID of the project created by infra/bootstrap."
  type        = string
}

variable "region" {
  description = "Region for everything in this module, the same as in infra/bootstrap. Can't be changed later, because the database can't move."
  type        = string
}

variable "billing_account" {
  description = "Billing account ID, in the form XXXXXX-XXXXXX-XXXXXX. Used by the budget alert."
  type        = string
}

variable "monthly_budget" {
  description = "Google Cloud spend per month that triggers emails, in the billing account's currency. It does not stop anything."
  type        = number
  default     = 20

  validation {
    condition     = var.monthly_budget > 0 && floor(var.monthly_budget) == var.monthly_budget
    error_message = "monthly_budget must be a whole number above zero."
  }
}

variable "alert_email" {
  description = "Address for alerts and budget emails."
  type        = string
}

variable "owner_id" {
  description = "Telegram user ID of the only person the bot answers. scripts/push_secrets.py fills it in."
  type        = number
  sensitive   = true

  validation {
    condition     = var.owner_id > 0
    error_message = "owner_id must be a personal Telegram ID. Group IDs are negative."
  }
}

variable "owner_name" {
  description = "What the assistant calls you."
  type        = string
}

variable "time_zone" {
  description = "Your time zone, such as Europe/London. The app refuses to start with one it doesn't know."
  type        = string
}

variable "decimal_separator" {
  description = "What you write decimals with in your sheets: a point or a comma."
  type        = string
  default     = "."

  validation {
    condition     = contains([".", ","], var.decimal_separator)
    error_message = "decimal_separator must be . or ,"
  }
}

variable "instructions_file" {
  description = "File with your own instructions for the assistant, as a path from the root of the repository. Its text is kept in the Terraform state and in Cloud Run's settings, so it is no place for passwords."
  type        = string
  default     = ""
}

variable "folder_id" {
  description = "ID of the shared Drive folder: the last part of its address."
  type        = string
}

variable "calendar_ids" {
  description = "IDs of the calendars shared with the bot. All are read, and new events go in the first. Empty leaves the calendar off."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.calendar_ids : trimspace(id) != ""])
    error_message = "calendar_ids must not have a blank entry."
  }
}

variable "image" {
  description = "Container image with its digest. While empty, Cloud Run, the /tick job and the /tick alert are not created."
  type        = string
  default     = ""

  validation {
    condition     = var.image == "" || can(regex("@sha256:[0-9a-f]{64}$", var.image))
    error_message = "image must end with @sha256: and the full digest."
  }
}

variable "file_creation_enabled" {
  description = "Gives the bot the drive-user-token secret. Turn on only after scripts/authorize_drive.py has stored a value, or Cloud Run can't start."
  type        = bool
  default     = false
}

variable "limits" {
  description = "Time and usage limits that differ from the defaults in src/assistant/config.py, such as { warn = 90 }."
  type        = map(number)
  default     = {}

  # The app ignores a name it doesn't know. tests/test_main.py compares this list with the app's.
  validation {
    condition = length(setsubtract(keys(var.limits), [
      "notice", "warn", "wrap_up", "stop", "google_call",
      "max_rounds", "daily_runs", "approval_hours", "idle_hours",
      "file_mb", "pdf_pages", "calendar_days", "calendar_events",
    ])) == 0
    error_message = "limits has a name that is not in Limits in src/assistant/config.py."
  }

  validation {
    condition     = alltrue([for value in values(var.limits) : value > 0 && floor(value) == value])
    error_message = "Each limit must be a whole number above zero."
  }

  # Cloud Run ends a request after 330 seconds. After the limit the bot still checks what was
  # saved and retries its reply, which can take over a minute.
  validation {
    condition     = lookup(var.limits, "stop", 180) <= 240
    error_message = "limits.stop must be at most 240 seconds."
  }
}
