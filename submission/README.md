# fleetctl: keep robotic clusters up to date

A deployment system for robotic clusters. It has two parts: a **Python CLI** (`fleetctl`) and
**Terraform** infrastructure, and everything runs locally against the
[Floci](https://floci.io) AWS emulator.

A cluster is a set of module servers (arm, fluid transfer, incubator, centrifuge). Each runs a
dockerized module service (an image in **ECR**) and a per-instance config (a zip in **S3**). The
module servers are EC2 instances.

| Requirement | Command |
|---|---|
| Identify when new artifacts are available | `fleetctl artifacts outdated [--exit-code]` |
| Display which versions are deployed on each device | `fleetctl status [--live] [--updates]` |
| Deploy an artifact to one or more devices | `fleetctl deploy image arm:1.1.0 --to arm1,arm2` / `fleetctl deploy config 1.1.0 --type arm` |
| **Bonus:** deploy validated collections as a unit | `fleetctl release validate\|deploy releases/cluster-a/2.0.0.yaml` |

## Quickstart (about 3 minutes)

Requires Docker, Terraform ≥ 1.5, Python 3.12 and Make.

```bash
make venv install      # pip + pip-tools, hashed lock files
make floci-up          # pinned Floci 2.5.0
make infra-up          # Terraform → KMS, S3, ECR, DynamoDB, IAM, 14 EC2 module servers in 2 clusters
make seed              # build/push 1.0.0 images + configs, deploy release 1.0.0
make seed-updates      # publish 1.1.0 / 2.0.0 artifacts (and one deliberately broken config)
make demo              # scripted walkthrough of every feature
```

`make check` runs every quality gate: ruff, `mypy --strict`, bandit, pip-audit, checkov,
pytest with ≥ 90% branch coverage (currently 98%), and Sphinx docs built with `-W`.
`make test-integration` runs the end-to-end tests against Floci.

## How it works

```mermaid
flowchart LR
    CLI[fleetctl] -- tags→digest, labels --> ECR[(ECR: immutable semver tags)]
    CLI -- sha256 metadata, presign --> S3[(S3: per-device config zips)]
    CLI -- locks, audit --> DDB[(DynamoDB)]
    CLI -- SendCommand --> SSM[SSM Run Command]
    SSM -. agent polls out .-> DEV[module servers behind customer router]
    DEV -- manifest by digest --> ECR
    DEV -- presigned GET --> S3
```

* **Deploy channel: SSM Run Command.** It works with outbound-only connectivity and gives exit
  codes, output and an audit trail, with no custom agent.
* **Device script** (`src/fleetctl/device/deploy.sh`), in five steps:
  1. Stage: download the config and verify its sha256, then unzip safely.
  2. Pull: fetch the image manifest by digest and verify it.
  3. Switch: stop the old service and start the new one.
  4. Health check.
  5. Commit `state.json`, or **roll back on the device**.
* **Safety rails.** The plan comes first with `--dry-run` and confirmation. Image↔config schema
  compatibility is checked from image labels. DynamoDB locks prevent concurrent deploys.
  Batches stop on the first failure.
* **Releases** are YAML manifests in git, validated by a pydantic schema and a checklist (full
  coverage, artifacts exist, checksums, zip contents, compatibility). They deploy
  **all-or-nothing**: every device is locked up front, and if any device fails, the devices
  already updated are rolled back.
* **State.** The device's `state.json` is the source of truth. EC2 tags are a fast cache, and
  `status --live` shows drift between the two.
* **Security.** fleetctl refuses to run against real AWS without `--allow-real-aws`. Other
  controls:
  - every value sent to a root shell passes an allow-list check and is quoted
  - zip-slip and zip-bomb checks
  - devices get no S3 permissions, only presigned URLs
  - one KMS key with rotation encrypts everything
  - IMDSv2 is required
  - images are pinned by digest

## What's simulated

Floci instances are real containers and every AWS interaction is real. That includes SSM
executing the script, S3 and registry downloads, digest and checksum verification, and health
checks. The **only** simulated step is `docker run` on the device, because the instances have no
Docker daemon. A stub process stands in for the module service and validates its config like the
real one would. Details: [docs/floci-notes.md](docs/floci-notes.md) and
[ADR 0008](docs/decisions/0008-simulation-boundary.md).

## Documentation

`make docs` builds the Sphinx site in `docs/_build/html` (open `index.html`). It contains:

* [Quickstart](docs/quickstart.md) and the [demo walkthrough](docs/demo.md)
* [Architecture](docs/architecture.md) with component, sequence and state diagrams
* [Security](docs/security.md): threat model and controls
* [Decision records](docs/decisions/index.md): why Terraform, why SSM push, source of truth,
  per-device configs, versioning, locking/rollback, release format, simulation boundary, tooling
* [Development](docs/development.md): pip-tools workflow, quality gates, tests
* A **CLI reference** generated from Click and an **API reference** generated from docstrings

## Repository layout

```
src/fleetctl/          CLI + library (cli, deploy, releases, artifacts, inventory, ledger, ...)
src/fleetctl/device/   shell scripts executed on module servers via SSM
infra/                 Terraform (providers, variables, main, outputs, user_data template)
module_services/       Dockerfile + entrypoint for the module service images
scripts/               seed.py (publish artifacts), demo.sh, spikes/ (phase-1 Floci experiments)
releases/              release manifests per cluster (+ an intentionally invalid example)
tests/unit/            moto + fake devices, ~125 tests, no network
tests/integration/     real Floci end-to-end tests (cluster-b)
docs/                  Sphinx sources
```

## Known limitations / next steps

* Sign images (cosign) and configs/releases (KMS), and verify the signatures on the device.
* Canary + soak stages, maintenance windows, and an "unsafe to interrupt" signal from the robot.
* A device reconciler for self-healing after reboot (SSM is push-only).
* Remote Terraform state, and SSM hybrid activations for real on-prem servers.
