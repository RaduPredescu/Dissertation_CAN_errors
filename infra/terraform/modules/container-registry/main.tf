resource "azurerm_container_registry" "this" {
  name                          = var.name
  resource_group_name           = var.resource_group_name
  location                      = var.location
  sku                           = var.sku
  admin_enabled                 = false
  public_network_access_enabled = true # Development only; tighten in a later stage.
  # AzureRM 4.x defaults to LegacyRegistryPermissions: AcrPull is valid for this mode.
  tags = var.tags
}
