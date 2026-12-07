variable "region" {
  description = "AWS region (Floci accepts any)."
  type        = string
  default     = "us-east-1"
}

variable "endpoint" {
  description = "AWS API endpoint. Floci by default."
  type        = string
  default     = "http://localhost:4566"
}

variable "clusters" {
  description = "Customer clusters: cluster id => { module type => number of modules }."
  type        = map(map(number))
  default = {
    "cluster-a" = { arm = 2, fluid = 4, incubator = 4, centrifuge = 1 }
    "cluster-b" = { arm = 1, incubator = 2 }
  }

  validation {
    condition = alltrue(flatten([
      for cluster, modules in var.clusters : [
        for type, count in modules : can(regex("^[a-z][a-z0-9-]*$", type)) && count >= 1 && count <= 20
      ]
    ]))
    error_message = "Module types must be lowercase identifiers and counts between 1 and 20."
  }
}

variable "ami_id" {
  description = "AMI for module servers. In Floci, ami-alpine boots a small Alpine container."
  type        = string
  default     = "ami-alpine"
}

variable "instance_type" {
  description = "Instance type for module servers."
  type        = string
  default     = "t3.micro"
}

variable "bucket_name" {
  description = "S3 bucket for config zips."
  type        = string
  default     = "fleet-artifacts"
}

variable "table_name" {
  description = "DynamoDB table for deploy locks and history."
  type        = string
  default     = "fleet-deployments"
}
