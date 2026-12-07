# Quickstart

## Prerequisites

* Docker (Desktop) 23+, Terraform ≥ 1.5, Python 3.12, GNU Make
* ~2 GB of free memory (Floci + 14 tiny instance containers)

## From zero to a deployed fleet (about 3 minutes)

```bash
make venv install     # .venv from hashed lock files (pip + pip-tools)
make floci-up         # pinned Floci 2.5.0 on localhost:4566
make infra-up         # Terraform: KMS, S3, ECR, DynamoDB, IAM, 14 EC2 "module servers"
make seed             # build/push v1.0.0 images + configs, deploy release 1.0.0 everywhere
make seed-updates     # publish newer artifacts (1.1.0, 2.0.0, one deliberately broken config)
make demo             # scripted walkthrough (DEMO_INTERACTIVE=1 to pause between steps)
```

Then try it yourself:

```bash
source .venv/bin/activate
export AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test   # Floci accepts anything
fleetctl status                         # what runs where (R4)
fleetctl artifacts outdated             # what's newer (R3)
fleetctl deploy image arm:1.1.0 --to arm1,arm2 --dry-run   # (R5)
fleetctl release validate releases/cluster-a/2.0.0.yaml     # bonus
fleetctl release deploy   releases/cluster-a/2.0.0.yaml
fleetctl --cluster cluster-b status     # a second customer
fleetctl history
```

## Configuration

All settings are environment variables (a `.env` file is read by the Makefile; see
`.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `FLEETCTL_ENDPOINT_URL` | `http://localhost:4566` | AWS endpoint for the CLI |
| `FLEETCTL_DEVICE_ENDPOINT_URL` | `http://floci:4566` | Endpoint as seen *from a device* |
| `FLEETCTL_CLUSTER` | `cluster-a` | Default cluster (`--cluster` overrides) |
| `FLEETCTL_BUCKET` / `FLEETCTL_TABLE` | `fleet-artifacts` / `fleet-deployments` | Must match Terraform outputs |
| `FLEETCTL_COMMAND_TIMEOUT` | `60` | Seconds to wait for a device command |
| `FLEETCTL_HEALTH_TIMEOUT` | `15` | Seconds a device waits for a healthy service |
| `FLEETCTL_OPERATOR` | your username | Recorded in locks and history |

fleetctl **refuses to talk to anything but a local emulator** unless you pass `--allow-real-aws`.

## Tear down

```bash
make floci-down   # removes Floci, every instance container and the Terraform state
```
