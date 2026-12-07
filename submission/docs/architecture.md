# Architecture

## Components

```mermaid
flowchart LR
    subgraph Operator laptop
        CLI[fleetctl CLI]
    end
    subgraph AWS / Floci
        ECR[(ECR<br/>module-&lt;type&gt;<br/>immutable semver tags)]
        S3[(S3<br/>configs/&lt;cluster&gt;/&lt;device&gt;/&lt;ver&gt;.zip<br/>sha256 + schema metadata)]
        DDB[(DynamoDB<br/>locks + history)]
        SSM[SSM Run Command]
        EC2[EC2 API<br/>tags = state cache]
    end
    subgraph "Customer site (behind router)"
        D1[arm1 module server]
        D2[arm2 module server]
        D3[incubator1 …]
    end
    CLI -- list / resolve / labels --> ECR
    CLI -- list / HEAD / presign --> S3
    CLI -- lock / audit --> DDB
    CLI -- describe / tag --> EC2
    CLI -- SendCommand --> SSM
    SSM -. agent polls outbound .-> D1 & D2 & D3
    D1 -- manifest by digest --> ECR
    D1 -- presigned GET --> S3
```

The operator never connects to a device directly. Every device action goes through
**SSM Run Command**. The SSM agent polls *out* to AWS, so this works for module servers behind a
customer's router with no inbound ports. Devices hold **no S3 credentials**: they download configs
through short-lived presigned URLs. Their IAM role only allows pulling module images and talking
to SSM.

## Code layout

| Module | Responsibility | Talks to AWS? |
|---|---|---|
| `cli` | Parse arguments, call services, render output | via `App` |
| `settings` | Env configuration, **real-AWS guard** | no |
| `aws` | The one place boto3 clients are created | creates them |
| `artifacts` | Discover/resolve images (incl. labels) and configs; find updates | ECR, S3 |
| `inventory` | Devices from EC2 tags, state cache, live probe and drift | EC2, SSM |
| `deploy` | Plan (pure) and execute: batches, locks, history, rollback | via deps |
| `releases` | Manifest schema, validation checklist, release plan | via deps |
| `device_script` | Render the shell scripts safely; parse their output | no |
| `configzip` | Static zip inspection (zip-slip, bombs, `module.json`) | no |
| `executor` | `DeviceExecutor` protocol + SSM implementation | SSM |
| `ledger` | DynamoDB locks and audit history | DynamoDB |
| `render` | Rich tables / JSON | no |

Dependencies are passed in explicitly (clients, executor, fetcher). That is what makes the unit
tests fast and network-free: moto for AWS, plus a `FakeDevices` executor that interprets the
rendered deploy script.

## Deploy flow

```mermaid
sequenceDiagram
    autonumber
    participant Op as fleetctl
    participant AWS as ECR / S3
    participant DB as DynamoDB
    participant SSM
    participant Dev as Module server
    Op->>AWS: resolve tag→digest, read labels, HEAD config (sha256, schema)
    Op->>Op: plan: select devices, compatibility check, skip no-ops
    Op-->>Op: --dry-run? print plan and stop
    Op->>DB: conditional put LOCK#instance (per batch, or all up front for releases)
    Op->>AWS: presign config URL (15 min)
    Op->>SSM: SendCommand(deploy.sh with quoted variables)
    SSM->>Dev: run as root
    Dev->>AWS: GET config (presigned) → verify sha256 → unzip safely
    Dev->>AWS: GET manifest by digest → verify sha256
    Dev->>Dev: stop old service, start new, wait for health
    alt healthy
        Dev->>Dev: commit state.json
    else unhealthy
        Dev->>Dev: restart previous image+config (exit 3)
    end
    Dev-->>Op: FLEETCTL_STATE + FLEETCTL_RESULT lines
    Op->>AWS: write fleetctl:* tags from the device-reported state
    Op->>DB: history entry, release lock
```

## Two levels of rollback

1. **On the device** (every deploy): if the new service doesn't become healthy within
   `FLEETCTL_HEALTH_TIMEOUT` seconds, `deploy.sh` restarts the previous image and config and
   exits `3` (`rolled_back`). If the download or verification fails, the old service is never
   stopped (exit `2`, `failed`).
2. **Across the cluster** (releases only, `atomic=True`): all device locks are taken before
   anything changes. If any device fails, every device that already succeeded in this release
   is redeployed with its previous image and config, so the cluster is never left half-upgraded.

```mermaid
stateDiagram-v2
    [*] --> Staged: config downloaded + sha256 ok,<br/>manifest digest ok
    [*] --> Failed: download / checksum / digest error<br/>(old service untouched)
    Staged --> Switching: stop old, start new
    Switching --> Committed: healthy → write state.json
    Switching --> RolledBack: unhealthy → restart previous
    RolledBack --> [*]: exit 3
    Committed --> [*]: exit 0
    Failed --> [*]: exit 2
```

## State: source of truth vs cache

* **Source of truth**: `/opt/module/state.json` on the device, written only after a healthy start.
* **Cache**: `fleetctl:*` EC2 tags, written by the CLI from the state the device *reports* after
  each deploy. `fleetctl status` reads only the tags, in one `DescribeInstances` call.
* **Drift**: `fleetctl status --live` reads `state.json` from every device over SSM and flags any
  difference from the tags (for example after a manual change on the device).

## Compatibility model

Each image declares the config schema it understands (`com.multiplylabs.config-schema` label).
Each config zip records its schema (`schema-version` metadata). A deploy is refused if a device
would end up with an image and config that disagree. This is why `arm:2.0.0` (schema 2) can only
ship together with arm configs `2.0.0`, which is exactly what a release is for.
