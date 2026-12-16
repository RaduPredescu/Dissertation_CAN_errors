variable "subscription_id" {
  type = string
}
variable "location" {
  type    = string
  default = "germanywestcentral"
}
variable "resource_group_name" {
  type    = string
  default = "rg-canlab-tfstate"
}
variable "storage_account_name" {
  description = "Globally unique Azure Storage account name: 3-24 lowercase letters and digits."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.storage_account_name))
    error_message = "Storage account name must be 3-24 lowercase letters and digits."
  }
}
