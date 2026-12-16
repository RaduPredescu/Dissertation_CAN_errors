# Migrate state addresses from the original v0.8/v0.9 monolithic root.
# If the old resources are already in the SAME state, Terraform can move their
# addresses without deleting/re-creating the Azure resources.
moved {
  from = azurerm_container_registry.main
  to   = module.container_registry.azurerm_container_registry.this
}

moved {
  from = azurerm_kubernetes_cluster.main
  to   = module.aks.azurerm_kubernetes_cluster.this
}

