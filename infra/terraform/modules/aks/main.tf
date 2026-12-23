# The control plane needs rights on the (customer-owned) node subnet before the cluster is created, so a
# user-assigned identity is created first and granted Network Contributor on that subnet.
resource "azurerm_user_assigned_identity" "control_plane" {
  name                = "id-${var.name}-cp"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_role_assignment" "subnet" {
  count = var.manage_role_assignments ? 1 : 0

  scope                = var.subnet_id
  role_definition_name = "Network Contributor"
  principal_id         = azurerm_user_assigned_identity.control_plane.principal_id
}

resource "azurerm_kubernetes_cluster" "this" {
  name                = var.name
  location            = var.location
  resource_group_name = var.resource_group_name
  dns_prefix          = var.name
  sku_tier            = var.sku_tier

  # Explicitly required in recent AzureRM provider schemas.
  node_provisioning_profile {
    mode = "Manual"
  }

  oidc_issuer_enabled       = true
  workload_identity_enabled = true

  default_node_pool {
    name            = "system"
    node_count      = var.node_count
    vm_size         = var.node_vm_size
    os_disk_size_gb = 64
    vnet_subnet_id  = var.subnet_id

    # Azure fills these in anyway; declaring the values it reports keeps every plan from showing them as removals.
    upgrade_settings {
      max_surge                     = "10%"
      drain_timeout_in_minutes      = 0
      node_soak_duration_in_minutes = 0
    }
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.control_plane.id]
  }

  # Managed NGINX ingress controller (ingress class webapprouting.kubernetes.azure.com) with a public load balancer IP.
  # No DNS zone is bound: add dns_zone_ids later when a domain exists.
  dynamic "web_app_routing" {
    for_each = var.enable_web_app_routing ? [1] : []
    content {
      dns_zone_ids = []
    }
  }

  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
    load_balancer_sku   = "standard"
    network_policy      = var.network_policy
    network_data_plane  = var.network_policy == "cilium" ? "cilium" : null
    pod_cidr            = var.pod_cidr
    service_cidr        = var.service_cidr
    dns_service_ip      = var.dns_service_ip
  }

  tags = var.tags

  depends_on = [azurerm_role_assignment.subnet]
}
