# Floci notes

These are findings from the phase 1 spikes (`scripts/spikes/`) against **Floci 2.5.0** (`floci/floci:2.5.0`),
checked on 2026-11-21. Every statement below was observed directly, not taken from the docs.

## Setup

| Item | Value |
|---|---|
| Image | `floci/floci:2.5.0`, community edition, no licence key needed |
| Endpoint (host) | `http://localhost:4566` |
| Endpoint (from inside an EC2 instance) | `http://floci:4566` |
| Credentials | any non-empty values (we use `test` / `test`) |
| Account / region | `000000000000` / `us-east-1` |
| Health | `GET http://localhost:4566/_floci/health` |
| Required mount | `/var/run/docker.sock`: EC2, ECR and SSM Run Command spawn real containers |

## EC2: module servers

- `RunInstances` starts a **real container** named `floci-aws-ec2-<instance-id>` from the AMI's image.
  `ami-alpine` gives a small Alpine Linux box (`curl`, `wget`, `unzip`, `sha256sum`, and BusyBox are available).
- **UserData runs** at boot as root.
- Tags are fully supported (`TagSpecifications`, `CreateTags`, filtering with `tag:Key`).
- Each instance joins the Floci VPC network, and `floci` resolves to the emulator,
  so devices can reach S3, SSM and the ECR registry at `http://floci:4566`.
- IMDS (`169.254.169.254`) answers. It serves IAM credentials only when an instance profile is attached.
- **There is no Docker daemon inside an instance** (no CLI, no socket). Module services cannot really
  `docker run`. **That one step is simulated** (see "Simulation boundary" below).

## SSM Run Command: the deploy channel

- `SendCommand` with `AWS-RunShellScript` executes inside the instance container as `root`.
- `GetCommandInvocation` returns `Status`, `ResponseCode`, `StandardOutputContent` and `StandardErrorContent`.
  It raises `InvocationDoesNotExist` for a moment after `SendCommand`, so callers must retry.
- A shell script of ~100 lines passed in `commands` works fine.

## ECR: module service images

- Repositories are backed by a real `registry:2` container. Standard `docker login` / `docker push` work against
  `000000000000.dkr.ecr.us-east-1.localhost:4566/<repo>`. Any password is accepted.
- **`imageTagMutability=IMMUTABLE` is enforced**: re-pushing an existing tag is rejected.
- `DescribeImages` returns the digest, tags and push time. `imageSizeInBytes` is always 0.
- `BatchGetImage` + `GetDownloadUrlForLayer` work, so the CLI can read **image labels**
  (index → platform manifest → config blob) using the same API calls as real AWS.
- `scanOnPush` is accepted, but **`DescribeImageScanFindings` is unsupported**. Vulnerability scanning can't be demoed.
- Docker Desktop pushes an OCI image index (with an attestation manifest), so tag digests are index digests.
- From a device, the registry is reachable through `http://floci:4566/v2/...` when the request sends
  `Host: 000000000000.dkr.ecr.us-east-1.localhost:4566`. A device can therefore fetch a manifest
  **by digest** and verify its sha256.

## S3: config zips

- Versioning, user metadata (`x-amz-meta-*`) and presigned GET URLs work.
- A presigned URL generated with endpoint `http://floci:4566` can be fetched from inside a device with plain
  `curl`, so **devices need no S3 credentials**.

## DynamoDB: locks and history

- Conditional writes (`attribute_not_exists(pk)`) are enforced, which makes them a reliable per-device lock.

## Not emulated, or different from AWS

- Security groups are stored but not enforced by default. VPC routing, NAT and NACLs are not emulated.
- Vulnerability scan findings are unavailable.
- The SSM agent isn't a separate process. Floci `docker exec`s commands straight into the instance.
- State is in-memory by default: restarting the `floci` container wipes everything (run `make infra-up seed` again).
- **Except** two named Docker volumes, `floci-aws-ecr-registry-data` (pushed images) and
  `floci-aws-ec2-volumes`. On start-up Floci rebuilds ECR repositories from the registry volume, so
  a later `terraform apply` fails with `RepositoryAlreadyExistsException`. `make floci-down` removes
  both volumes (found by the clean-slate rebuild test).

## Simulation boundary

| Step | Real in Floci | Production equivalent |
|---|---|---|
| Discover artifacts (ECR, S3) | ✅ real API | same |
| Command a device (SSM Run Command) | ✅ real API, real shell in the device | same |
| Download and verify config zip (presigned URL + sha256) | ✅ real | same |
| Verify image manifest by digest from the device | ✅ real registry call | `docker pull <repo>@<digest>` |
| Run the module service container | ❌ **simulated**: a stub process reads the config and writes a heartbeat | `docker run` / systemd unit |
| Health check | ✅ real check of the stub's heartbeat | HTTP `/healthz` of the module service |
