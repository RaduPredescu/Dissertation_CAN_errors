# The single project resource group (also holds the Terraform state storage account) is created once outside
# Terraform, so `terraform destroy` can never delete the state it depends on.
data "azurerm_resource_group" "main" {
  name = local.resource_group_name
}

module "container_registry" {
  source              = "./modules/container-registry"
  name                = var.acr_name
  resource_group_name = data.azurerm_resource_group.main.name
  location            = data.azurerm_resource_group.main.location
  sku                 = var.acr_sku
  tags                = local.common_tags
}

module "network" {
  source              = "./modules/network"
  name                = local.vnet_name
  resource_group_name = data.azurerm_resource_group.main.name
  location            = data.azurerm_resource_group.main.location
  address_space       = var.vnet_address_space
  aks_subnet_prefix   = var.aks_subnet_prefix

  ingress_ports           = var.ingress_ports
  ingress_source_prefixes = var.ingress_source_prefixes
  tags                    = local.common_tags
}

module "aks" {
  source              = "./modules/aks"
  name                = local.aks_name
  resource_group_name = data.azurerm_resource_group.main.name
  location            = data.azurerm_resource_group.main.location
  node_count          = var.node_count
  node_vm_size        = var.node_vm_size
  sku_tier            = var.aks_sku_tier
  network_policy      = var.aks_network_policy
  subnet_id           = module.network.aks_subnet_id
  pod_cidr            = var.pod_cidr
  service_cidr        = var.service_cidr
  dns_service_ip      = var.dns_service_ip

  enable_web_app_routing  = var.enable_web_app_routing
  manage_role_assignments = var.manage_role_assignments
  tags                    = local.common_tags
}

# AKS pulls container images with its KUBELET identity, not its control-plane identity.
module "acr_pull" {
  count             = var.manage_role_assignments ? 1 : 0
  source            = "./modules/acr-pull"
  registry_id       = module.container_registry.id
  kubelet_object_id = module.aks.kubelet_object_id
}
