# Demo walkthrough

`make demo` runs `scripts/demo.sh`, which tells the following story on cluster-a
(11 module servers). Each step maps to a requirement.

| Step | Command | What it shows |
|---|---|---|
| 1 | `status` | **R4.** Versions per device, from tags the devices reported |
| 2 | `artifacts list --type arm` | Published images (digests) and per-device configs |
| 3 | `artifacts outdated` | **R3.** Semver comparison against what each device runs |
| 4 | `deploy image arm:2.0.0 --all` | **Refused**: the image needs config schema 2, devices have schema 1 |
| 5 | `deploy image arm:1.1.0 --to arm1` | **R5.** Dry-run plan, then a real deploy; config kept |
| 6 | `deploy config 1.1.0 --type incubator` | incubator2's config is broken, so **on-device rollback**; the others update |
| 7 | `release validate …/invalid-2.0.0.yaml` | Bonus: coverage, content inspection and compatibility failures |
| 8 | `release deploy …/2.0.0.yaml` | Bonus: image and configs move together, validated, as a unit |
| 9 | `status --live` | Devices report their own state; no drift |
| 10 | `docker pause` incubator4, then `release deploy …/1.1.0.yaml` | **All-or-nothing**: ten devices update, incubator4 can't, so all ten roll back |
| 11 | `history` | Audit trail: who, what, from→to, outcome |

## Talking points

* **Why can't I just deploy `arm:2.0.0`?** Image labels declare the config schema the image
  understands. A deploy that would mismatch is refused before any device is touched. Releases
  exist to move coupled artifacts together.
* **What happens if a device dies halfway?** Look at step 10. Locks are taken on every device
  first, then batches run, then everything that changed is reverted.
* **What's real here?** Everything except `docker run` on the device. See
  [Floci notes](floci-notes.md) and [ADR 0008](decisions/0008-simulation-boundary.md).

## Live-coding ideas

* `--canary N`: deploy to N devices, soak, then continue (a hook in `Deployer.execute`).
* A new module type: add it to `infra/variables.tf` and `scripts/seed.py`'s `HARDWARE`. No CLI change.
* `fleetctl rollback <device>`: redeploy the `previous` state recorded in `state.json.prev` / history.
* `artifacts outdated --notify`: post to Slack/SNS when updates appear (cron + `--exit-code`).
