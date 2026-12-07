variable "region" {
  description = "AWS region for every resource."
  type        = string
  default     = "us-east-2"
}

variable "name" {
  description = "Name prefix and Project tag."
  type        = string
  default     = "conductor"
}

variable "instance_type" {
  description = "One node runs the whole docker compose stack."
  type        = string
  default     = "t3.large"
}

variable "root_volume_gb" {
  description = "Encrypted gp3 root volume size."
  type        = number
  default     = 40
}

variable "live_window_days" {
  description = "Planned days the node runs before teardown. Used for the cost estimate and a tag."
  type        = number
  default     = 14
}

variable "ssh_cidr" {
  description = "The only CIDR allowed to reach port 22, for example YOUR_IP/32. No default."
  type        = string

  validation {
    condition     = can(cidrhost(var.ssh_cidr, 0))
    error_message = "ssh_cidr must be an IPv4 CIDR such as 203.0.113.7/32."
  }

  validation {
    condition     = can(cidrhost(var.ssh_cidr, 0)) && tonumber(split("/", var.ssh_cidr)[1]) > 0
    error_message = "ssh_cidr may not be 0.0.0.0/0 (or any /0): SSH must not be open to the internet."
  }
}

variable "ssh_public_key" {
  description = "OpenSSH public key for the ubuntu user."
  type        = string
}

variable "budget_email" {
  description = "Address for the AWS Budgets alerts."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_email))
    error_message = "budget_email must be an email address."
  }
}

variable "budget_alert_thresholds_usd" {
  description = "Actual monthly spend, in USD, that sends an email."
  type        = list(number)
  default     = [20, 50, 80]
}

variable "domain" {
  description = "Hostname Caddy serves with automatic HTTPS. Empty: PUBLIC_IP.sslip.io."
  type        = string
  default     = ""
}

variable "repo_url" {
  description = "Git repository the node checks out."
  type        = string
  default     = "https://github.com/VijayChamakuri/conductor.git"
}

variable "git_ref" {
  description = "Branch, tag, or commit the node runs."
  type        = string
  default     = "main"
}

variable "github_app_id" {
  description = "GitHub App id (not secret). Empty: the webhook stays off."
  type        = string
  default     = ""
}

variable "github_repos" {
  description = "owner/name repositories the GitHub App acts on."
  type        = list(string)
  default     = []
}

variable "github_dry_run" {
  description = "Render and store triage comments without posting them."
  type        = bool
  default     = true
}

variable "playground_auth" {
  description = "github, invite, or off."
  type        = string
  default     = "invite"

  validation {
    condition     = contains(["github", "invite", "off"], var.playground_auth)
    error_message = "playground_auth must be github, invite, or off."
  }
}

variable "github_oauth_client_id" {
  description = "GitHub OAuth app client id (not secret), for playground_auth = github."
  type        = string
  default     = ""
}

variable "daily_spend_cap_usd" {
  description = "Node-wide cap on model spend per UTC day (CONDUCTOR_DAILY_SPEND_CAP_USD)."
  type        = string
  default     = "1.00"
}

variable "force_destroy_bucket" {
  description = "Let terraform destroy delete a non-empty trajectory bucket. Set only after downloading it."
  type        = bool
  default     = false
}
