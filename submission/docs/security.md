# Security

## Threat model

| Threat | Example | Controls in this repo |
|---|---|---|
| **Tampered or swapped image** | Someone re-pushes `module-arm:1.1.0` with different code | ECR tags are **immutable** (enforced, verified in Floci). Deploys pin the **digest**, and the device re-computes the manifest sha256 before switching. The base image is pinned by digest in the Dockerfile. |
| **Tampered config** | Config zip modified in S3 or in transit | sha256 is recorded as object metadata at publish time. The **device verifies it** before unzipping. `release validate` also downloads and checks it. |
| **Malicious archive** | `../../etc/passwd`, symlinks, zip bombs | Static inspection in Python (`configzip`: paths, symlinks, ratio and size limits). On the device: size cap, extraction into a fresh directory, symlinks rejected. |
| **Command injection into a root shell** | A tag like `1.0;reboot` | Every value interpolated into `deploy.sh` must pass a strict **allow-list regex** and is then `shlex.quote`d. Tests cover injection attempts. |
| **Compromised device** | Attacker on a module server | Instance role is **least privilege**: ECR pull on module repos, SSM agent APIs, KMS decrypt. **No S3 access**: configs come via 15-minute presigned URLs for that one object. No inbound ports (security group). IMDSv2 required. |
| **Operator error** | Deploying to the wrong devices or an incompatible image | Exactly one selector (`--to`/`--type`/`--all`). Plan + `--dry-run`, then confirmation. Image↔config schema check. Releases validate coverage, existence, checksums and compatibility before anything changes. |
| **Accidentally hitting real AWS** | Wrong env var during the demo | The client factory **refuses non-local endpoints** unless `--allow-real-aws` is passed. Tested. |
| **Concurrent deploys** | Two operators on the same device | DynamoDB conditional-write **locks** with expiry. Releases lock every device up front. |
| **Vulnerable dependencies** | CVE in a transitive package | Fully **hashed** pip-tools lock files (`pip install --require-hashes`). `pip-audit --strict` on both lock files in `make security`. |
| **Insecure infrastructure** | Public bucket, unencrypted table | `checkov` in `make security` (71 passed, 0 failed). Each skip is justified inline next to the resource. One KMS CMK with rotation encrypts S3, ECR and DynamoDB. Public access is blocked. |
| **Secrets in the repo** | Committed credentials | None exist (Floci uses dummy creds; Terraform reads env vars). `.env` is gitignored, and a pre-commit hook blocks committing it. |
| **No audit trail** | "Who deployed what?" | DynamoDB history (operator, from→to, status, reason) via `fleetctl history`, plus SSM command history. |

## Static analysis in CI (`make check`)

* `ruff` with the `S` (flake8-bandit) rules, plus `bandit -r src`.
* `mypy --strict` with typed boto3 stubs.
* `pip-audit --strict --require-hashes` on runtime and dev locks.
* `checkov` (pinned container image) on `infra/`.

## Known gaps / production next steps

* **Artifact signing**: sign images with cosign/Sigstore and config zips with KMS, and verify
  signatures on the device. Today integrity relies on digests and checksums recorded by the
  publisher, so a publisher compromise isn't covered.
* **Signed release manifests**: releases live in git (reviewed via PR). Signing them would let
  devices verify that a release was approved.
* **Vulnerability scanning**: `scanOnPush` is enabled, but Floci doesn't return findings. In AWS,
  `release validate` should fail on HIGH/CRITICAL findings.
* **Presigned URLs appear in SSM command parameters**. They expire after 15 minutes and are
  scoped to one object, but a stricter design would let the device fetch with its own role and
  a narrowly scoped S3 policy, or use SSM parameter encryption.
* **Per-cluster RBAC**: IAM conditions on the `Cluster` tag so an operator can only deploy to
  their customers' clusters.
