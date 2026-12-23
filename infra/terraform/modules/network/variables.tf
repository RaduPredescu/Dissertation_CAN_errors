variable "name" { type = string }
variable "resource_group_name" { type = string }
variable "location" { type = string }
variable "address_space" { type = list(string) }
variable "aks_subnet_prefix" { type = string }
variable "tags" { type = map(string) }
variable "ingress_ports" { type = list(string) }
variable "ingress_source_prefixes" { type = list(string) }
