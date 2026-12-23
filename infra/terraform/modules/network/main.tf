resource "azurerm_virtual_network" "this" {
  name                = var.name
  location            = var.location
  resource_group_name = var.resource_group_name
  address_space       = var.address_space
  tags                = var.tags
}

# Node subnet only: with Azure CNI Overlay, pods take addresses from the overlay CIDR, not from this subnet.
resource "azurerm_subnet" "aks" {
  name                 = "snet-aks"
  resource_group_name  = var.resource_group_name
  virtual_network_name = azurerm_virtual_network.this.name
  address_prefixes     = [var.aks_subnet_prefix]
}

# Inbound allow-list for the node subnet. Azure's default rules stay in force and do the rest: they allow traffic inside the VNet and
# the load balancer's health probes, and deny every other inbound flow (priority 65500). Outbound is left at the Azure defaults on
# purpose: nodes must reach the AKS control plane, ACR, DNS, Groq and OpenStreetMap, and a wrong deny rule breaks the cluster.
# AKS keeps its own NSG on the node NICs (in the MC_ resource group); traffic must pass both, so the ingress ports are allowed here too.
resource "azurerm_network_security_group" "aks" {
  name                = "nsg-${var.name}-aks"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_network_security_rule" "ingress" {
  name                       = "allow-ingress-web"
  priority                   = 100
  direction                  = "Inbound"
  access                     = "Allow"
  protocol                   = "Tcp"
  source_port_range          = "*"
  destination_port_ranges    = var.ingress_ports
  destination_address_prefix = "*" # the ingress IP is created by AKS, so it is not known here
  # A service tag cannot be mixed with address ranges, hence the two forms.
  source_address_prefix       = contains(var.ingress_source_prefixes, "Internet") ? "Internet" : null
  source_address_prefixes     = contains(var.ingress_source_prefixes, "Internet") ? null : var.ingress_source_prefixes
  resource_group_name         = var.resource_group_name
  network_security_group_name = azurerm_network_security_group.aks.name
}

resource "azurerm_subnet_network_security_group_association" "aks" {
  subnet_id                 = azurerm_subnet.aks.id
  network_security_group_id = azurerm_network_security_group.aks.id
}
