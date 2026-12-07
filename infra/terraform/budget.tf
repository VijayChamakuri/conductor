# Email alerts on actual monthly spend at 20, 50, and 80 USD, before
# credits: AWS Budgets subtracts credits by default, so while credits pay
# the bill the actual cost stays near 0 and no alert would fire. The budget
# covers the whole account, not only these resources.

resource "aws_budgets_budget" "monthly" {
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(max(var.budget_alert_thresholds_usd...))
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_types {
    include_credit = false
  }

  dynamic "notification" {
    for_each = var.budget_alert_thresholds_usd

    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "ABSOLUTE_VALUE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.budget_email]
    }
  }
}
