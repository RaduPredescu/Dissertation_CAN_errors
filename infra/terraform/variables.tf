variable "subscription_id" {
  description = "Azure subscription ID; use the same subscription in az login."
  type        = string
  validation {
    condition     = can(regex("^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$", var.subscription_id))
    error_message = "subscription_id must be a valid UUID."
  }
}

variable "project" {
  description = "Lowercase prefix for RG and AKS (keep unchanged after first apply)."
  type        = string
  default     = "canlab"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,16}$", var.project))
    error_message = "Use 2–17 lowercase letters, digits or hyphens; start with a letter."
  }
}

variable "environment" {
  description = "Environment suffix (keep unchanged after first apply)."
  type        = string
  default     = "dev"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,12}$", var.environment))
    error_message = "Environment must be 1–13 lowercase letters, digits or hyphens."
  }
}

variable "acr_name" {
  description = "Globally unique ACR registry name (5–50 letters/digits, no hyphens)."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9]{5,50}$", var.acr_name))
    error_message = "ACR name must be 5–50 lowercase letters or digits."
  }
}

variable "acr_sku" {
  description = "ACR tier. Basic is sufficient for the initial development environment."
  type        = string
  default     = "Basic"
  validation {
    condition     = contains(["Basic", "Standard", "Premium"], var.acr_sku)
    error_message = "acr_sku must be Basic, Standard or Premium."
  }
}

variable "node_count" {
  description = "Number of system nodes. One D2as_v5 node cannot fit the 11 agent pods plus the AKS system pods (CPU requests), so the default is 2."
  type        = number
  default     = 2
  validation {
    condition     = var.node_count >= 1 && var.node_count <= 3 && floor(var.node_count) == var.node_count
    error_message = "node_count must be an integer between 1 and 3."
  }
}

variable "node_vm_size" {
  description = "AKS worker VM SKU; check capacity/quota in the chosen Azure region."
  type        = string
  default     = "Standard_D2as_v5"
}

variable "aks_sku_tier" {
  description = "AKS control plane tier (does not include VM or storage costs)."
  type        = string
  default     = "Free"
  validation {
    condition     = contains(["Free", "Standard", "Premium"], var.aks_sku_tier)
    error_message = "aks_sku_tier must be Free, Standard or Premium."
  }
}

variable "tags" {
  description = "Additional resource tags."
  type        = map(string)
  default     = {}
}

variable "aks_network_policy" {
  description = "Network policy engine for AKS (azure, calico, cilium) or null for none. Needed for the agents' Kubernetes NetworkPolicies to be enforced. Changing it on an existing cluster is expected to force replacement; run terraform plan first."
  type        = string
  default     = "cilium"
  validation {
    condition     = var.aks_network_policy == null || contains(["azure", "calico", "cilium"], coalesce(var.aks_network_policy, "none"))
    error_message = "aks_network_policy must be null, azure, calico or cilium."
  }
}

variable "vnet_address_space" {
  description = "Address space of the VNet."
  type        = list(string)
  default     = ["10.10.0.0/16"]
}

variable "aks_subnet_prefix" {
  description = "Node subnet (must be inside vnet_address_space). A /22 leaves room for roughly 1000 nodes' worth of IPs; far more than needed."
  type        = string
  default     = "10.10.0.0/22"
}

variable "pod_cidr" {
  description = "Overlay pod CIDR; must not overlap the VNet, service_cidr or any network you peer with."
  type        = string
  default     = "192.168.0.0/16"
}

variable "service_cidr" {
  description = "Kubernetes service CIDR; must not overlap the VNet or pod_cidr."
  type        = string
  default     = "10.200.0.0/16"
}

variable "dns_service_ip" {
  description = "Cluster DNS IP; must be inside service_cidr."
  type        = string
  default     = "10.200.0.10"
}

variable "enable_web_app_routing" {
  description = "Enable the managed NGINX ingress (AKS application routing add-on) that exposes the web UI and API gateway. Adds one public load balancer IP."
  type        = bool
  default     = true
}

variable "manage_role_assignments" {
  description = "Create the two role assignments (Network Contributor on the node subnet for the cluster identity, AcrPull on the registry for the kubelet) in Terraform. Set to false if you cannot create role assignments; an administrator then creates them once, outside Terraform."
  type        = bool
  default     = true
}

variable "ingress_ports" {
  description = "TCP ports the node-subnet NSG lets in from ingress_source_prefixes (the web ingress). Add 443 once the UI has HTTPS."
  type        = list(string)
  default     = ["80", "443"]
}

variable "ingress_source_prefixes" {
  description = "Who may reach the web ingress: [\"Internet\"] for everyone, or a list of CIDRs (for example your own address, \"203.0.113.7/32\") to lock the UI down. A service tag cannot be combined with CIDRs."
  type        = list(string)
  default     = ["Internet"]

  validation {
    condition     = length(var.ingress_source_prefixes) > 0 && (!contains(var.ingress_source_prefixes, "Internet") || length(var.ingress_source_prefixes) == 1)
    error_message = "Use [\"Internet\"] alone, or a list of CIDRs."
  }
}
