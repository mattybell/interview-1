# fleetctl

**fleetctl** keeps customers' robotic clusters up to date. A cluster is a set of module servers
(robotic arm, fluid transfer, incubator, centrifuge, …). Each server runs a dockerized module
service plus a per-instance config that points it at its hardware.

fleetctl is a Python CLI that:

* **identifies new artifacts**: module service images in ECR and config zips in S3
  (`fleetctl artifacts outdated`)
* **shows what each device runs**, from fast cached tags or directly from the device with drift
  detection (`fleetctl status --live`)
* **deploys an artifact to one or more devices**, with dry-run, compatibility checks, locks,
  health checks and automatic on-device rollback (`fleetctl deploy image|config`)
* **deploys validated releases as a unit** (bonus requirement): the release is all-or-nothing
  across the cluster (`fleetctl release validate|deploy`)

Everything runs locally against [Floci](https://floci.io), an AWS emulator. The infrastructure
is Terraform.

```{toctree}
:maxdepth: 2
:caption: Using fleetctl

quickstart
demo
cli
```

```{toctree}
:maxdepth: 2
:caption: Design

architecture
security
decisions/index
floci-notes
```

```{toctree}
:maxdepth: 2
:caption: Development

development
api
```
