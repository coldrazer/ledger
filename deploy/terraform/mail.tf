# Account email goes out through Amazon SES from no-reply@<mail domain>. Terraform creates the identity and prints
# the DKIM records to add to DNS (output mail_dkim_records); until they verify, and while the account is in the SES
# sandbox, SES only delivers to verified addresses. Request production access once before launch.
locals {
  mail_domain       = var.mail_domain != "" ? var.mail_domain : var.domain
  mail_from_address = "no-reply@${local.mail_domain}"
}

resource "aws_sesv2_email_identity" "mail" {
  email_identity = local.mail_domain
}

output "mail_dkim_records" {
  description = "CNAME records that let SES sign mail for the app's domain."
  value = [for t in aws_sesv2_email_identity.mail.dkim_signing_attributes[0].tokens : {
    name  = "${t}._domainkey.${local.mail_domain}"
    type  = "CNAME"
    value = "${t}.dkim.amazonses.com"
  }]
}
