# Existing manual deployment scripts read these output keys; keep them stable.
output "subscription_id" {
  value       = var.subscription_id
  description = "Target Azure subscription ID."
}

output "resource_group_name" {
  value       = data.azurerm_resource_group.main.name
  description = "Project resource group (AKS, ACR, VNet and Terraform state storage)."
}

output "aks_name" {
  value       = module.aks.name
  description = "AKS cluster name."
}

output "aks_id" {
  value       = module.aks.id
  description = "AKS resource ID."
}

output "acr_name" {
  value       = module.container_registry.name
  description = "ACR registry name."
}

output "acr_login_server" {
  value       = module.container_registry.login_server
  description = "ACR Docker registry URL without protocol."
}

output "acr_pull_role_assignment_id" {
  value       = one(module.acr_pull[*].id)
  description = "Role assignment granting kubelet AcrPull on ACR (null when manage_role_assignments is false)."
}

output "vnet_name" {
  value       = module.network.vnet_name
  description = "Virtual network containing the AKS node subnet."
}

output "aks_subnet_id" {
  value       = module.network.aks_subnet_id
  description = "Subnet ID of the AKS node pool."
}
