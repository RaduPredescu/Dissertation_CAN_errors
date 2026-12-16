locals {
  resource_group_name = "rg-${var.project}-${var.environment}"
  aks_name            = "aks-${var.project}-${var.environment}"
  vnet_name           = "vnet-${var.project}-${var.environment}"

  common_tags = merge(var.tags, {
    project     = var.project
    environment = var.environment
    managed_by  = "terraform"
  })
}
