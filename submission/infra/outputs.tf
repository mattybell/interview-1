output "bucket" {
  description = "Config zip bucket (FLEETCTL_BUCKET)."
  value       = aws_s3_bucket.artifacts.bucket
}

output "table" {
  description = "Deploy lock/history table (FLEETCTL_TABLE)."
  value       = aws_dynamodb_table.deployments.name
}

output "repositories" {
  description = "ECR repository URI per module type."
  value       = { for type, repo in aws_ecr_repository.module : type => repo.repository_url }
}

output "devices" {
  description = "Instance id per cluster/device."
  value       = { for key, inst in aws_instance.device : key => inst.id }
}
