locals {
  module_types = sort(distinct(flatten([for modules in values(var.clusters) : keys(modules)])))

  # "cluster-a/arm1" => { cluster = "cluster-a", type = "arm", name = "arm1" }
  devices = merge([
    for cluster, modules in var.clusters : merge([
      for type, count in modules : {
        for i in range(1, count + 1) : "${cluster}/${type}${i}" => {
          cluster = cluster
          type    = type
          name    = "${type}${i}"
        }
      }
    ]...)
  ]...)
}

data "aws_caller_identity" "current" {}

# ------------------------------------------------------------------------------------ KMS
# One customer-managed key encrypts every artifact store (S3, ECR, DynamoDB).
resource "aws_kms_key" "fleet" {
  description             = "fleetctl artifact and ledger encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 7
  policy                  = data.aws_iam_policy_document.kms.json
}

data "aws_iam_policy_document" "kms" {
  # checkov:skip=CKV_AWS_109:Key policies must reference the key itself as "*"; access is limited to this account's root.
  # checkov:skip=CKV_AWS_111:Same as above: "*" in a key policy means "this key".
  # checkov:skip=CKV_AWS_356:Same as above: "*" in a key policy means "this key".
  statement {
    sid       = "AccountAdmin"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }
}

resource "aws_kms_alias" "fleet" {
  name          = "alias/fleetctl"
  target_key_id = aws_kms_key.fleet.key_id
}

# ------------------------------------------------------------------------------------ S3: configs
resource "aws_s3_bucket" "artifacts" {
  # checkov:skip=CKV_AWS_144:Cross-region replication is out of scope for a local emulator.
  # checkov:skip=CKV_AWS_18:Access logging would need a second bucket; CloudTrail data events cover this in production.
  # checkov:skip=CKV2_AWS_62:No consumers for event notifications yet (would trigger 'new artifact' alerts).
  bucket        = var.bucket_name
  force_destroy = true
}

resource "aws_s3_bucket_versioning" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.fleet.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket                  = aws_s3_bucket.artifacts.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id
  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

# ------------------------------------------------------------------------------------ ECR: images
resource "aws_ecr_repository" "module" {
  for_each = toset(local.module_types)

  name                 = "module-${each.key}"
  image_tag_mutability = "IMMUTABLE" # a tag can never be re-pointed at different code
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = aws_kms_key.fleet.arn
  }
}

# ------------------------------------------------------------------------------------ DynamoDB
resource "aws_dynamodb_table" "deployments" {
  # checkov:skip=CKV2_AWS_16:On-demand billing; auto scaling does not apply.
  name         = var.table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = aws_kms_key.fleet.arn
  }
}

# ------------------------------------------------------------------------------------ IAM: device role
# Least privilege. Devices fetch configs through short-lived presigned URLs, so they get no S3
# permissions at all. They can only pull module images and talk to SSM.
data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "device" {
  name               = "fleet-module-server"
  assume_role_policy = data.aws_iam_policy_document.assume_ec2.json
}

data "aws_iam_policy_document" "device" {
  # checkov:skip=CKV_AWS_356:ecr:GetAuthorizationToken and the SSM agent channel APIs do not support resource-level permissions.
  # checkov:skip=CKV_AWS_111:Same as above (write actions are SSM agent channel APIs without resource scoping).
  statement {
    sid = "PullModuleImages"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = [for repo in aws_ecr_repository.module : repo.arn]
  }

  statement {
    sid       = "EcrAuthToken"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid       = "DecryptImageLayers"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.fleet.arn]
  }

  statement {
    sid = "SsmAgent"
    actions = [
      "ssm:UpdateInstanceInformation",
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
      "ec2messages:AcknowledgeMessage",
      "ec2messages:DeleteMessage",
      "ec2messages:FailMessage",
      "ec2messages:GetEndpoint",
      "ec2messages:GetMessages",
      "ec2messages:SendReply",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "device" {
  name   = "module-server"
  role   = aws_iam_role.device.id
  policy = data.aws_iam_policy_document.device.json
}

resource "aws_iam_instance_profile" "device" {
  name = "fleet-module-server"
  role = aws_iam_role.device.name
}

# ------------------------------------------------------------------------------------ network
data "aws_vpc" "default" {
  default = true
}

# Module servers sit behind the customer's router: no inbound traffic at all, outbound HTTPS only
# (SSM, ECR, S3). Floci stores but does not enforce security groups; this documents intent.
resource "aws_security_group" "device" {
  name        = "fleet-module-server"
  description = "Module servers: outbound HTTPS only, no inbound"
  vpc_id      = data.aws_vpc.default.id

  egress {
    description = "AWS APIs (SSM, ECR, S3) over HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ------------------------------------------------------------------------------------ EC2: devices
resource "aws_instance" "device" {
  # checkov:skip=CKV2_AWS_41:An instance profile IS attached (aws_iam_instance_profile.device).
  for_each = local.devices

  ami                    = var.ami_id
  instance_type          = var.instance_type
  iam_instance_profile   = aws_iam_instance_profile.device.name
  vpc_security_group_ids = [aws_security_group.device.id]
  monitoring             = true
  ebs_optimized          = true

  user_data = templatefile("${path.module}/templates/user_data.sh.tftpl", {
    cluster = each.value.cluster
    name    = each.value.name
    type    = each.value.type
  })

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required" # IMDSv2 only
  }

  root_block_device {
    encrypted = true
  }

  tags = {
    Name       = "${each.value.cluster}-${each.value.name}"
    Cluster    = each.value.cluster
    ModuleType = each.value.type
    ModuleName = each.value.name
  }
}
