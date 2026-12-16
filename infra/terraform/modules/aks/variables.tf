variable "name" { type = string }
variable "resource_group_name" { type = string }
variable "location" { type = string }
variable "node_count" { type = number }
variable "node_vm_size" { type = string }
variable "sku_tier" { type = string }
variable "tags" { type = map(string) }
variable "subnet_id" {
  description = "Subnet for the node pool."
  type        = string
}
variable "pod_cidr" { type = string }
variable "service_cidr" { type = string }
variable "dns_service_ip" { type = string }
variable "network_policy" {
  description = "Kubernetes network policy engine: azure, calico or cilium. null disables it."
  type        = string
  default     = null
  validation {
    condition     = var.network_policy == null || contains(["azure", "calico", "cilium"], coalesce(var.network_policy, "none"))
    error_message = "network_policy must be null, azure, calico or cilium."
  }
}
variable "enable_web_app_routing" {
  description = "Enable the managed NGINX ingress controller (AKS application routing add-on)."
  type        = bool
  default     = true
}
variable "manage_role_assignments" {
  description = "Create the Network Contributor assignment on the node subnet for the control-plane identity."
  type        = bool
  default     = true
}
