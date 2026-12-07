# 0001: Terraform for infrastructure

**Context.** The brief allows CloudFormation, Terraform or Pulumi. The infrastructure must run
against Floci.

**Options.**
* *CloudFormation*: Floci emulates it in-process, but the change-set and drift semantics on an
  emulator are hard to trust, and it's AWS-only.
* *Pulumi (Python)*: same language as the CLI. Adds a state backend and a second programming
  model to explain. Floci doesn't document it.
* *Terraform*: Floci documents it (provider `~> 6.0` with endpoint overrides). It's declarative,
  widely known, and `plan` shows intent clearly in a review.

**Decision.** Terraform. The provider sets explicit `endpoints` for every service used,
`skip_*` validation flags, and path-style S3. Credentials come from the environment.
`ignore_tags { key_prefixes = ["fleetctl:"] }` stops Terraform from undoing the state tags the
CLI writes.

**Tradeoffs.** State is a local file (fine for a demo, wrong for a team). Fleet shape is a
variable (`clusters = { "cluster-a" = { arm = 2, ... } }`), so adding a module is a one-line
change, but every device is a Terraform resource. That suits a lab, not thousands of factory
devices.

**In production.** Remote state (S3 + lock) per environment, a module per customer site, and
device *registration* (SSM hybrid activations for on-prem servers) instead of `aws_instance`.
