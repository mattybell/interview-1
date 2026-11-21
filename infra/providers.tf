terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Every service endpoint points at Floci. Credentials come from the environment
# (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, set by the Makefile), never from this file.
provider "aws" {
  region                      = var.region
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
  s3_use_path_style           = true

  endpoints {
    dynamodb = var.endpoint
    ec2      = var.endpoint
    ecr      = var.endpoint
    iam      = var.endpoint
    kms      = var.endpoint
    s3       = var.endpoint
    ssm      = var.endpoint
    sts      = var.endpoint
  }

  default_tags {
    tags = {
      Project   = "fleetctl"
      ManagedBy = "terraform"
    }
  }

  # fleetctl writes fleetctl:* tags on instances after each deploy (a cache of device state).
  # Terraform must not "fix" them back on the next apply.
  ignore_tags {
    key_prefixes = ["fleetctl:"]
  }
}
