terraform {
  required_version = ">= 1.6.0"

  backend "azurerm" {} # configured with -backend-config flags at `terraform init`

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = ">= 4.59.0, < 5.0.0"
    }
  }
}
