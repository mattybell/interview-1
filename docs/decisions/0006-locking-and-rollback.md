# 0006: Locks, batches and two levels of rollback

**Context.** Robots are physical: a half-applied update or two operators racing on one device
is worse than a slow deploy.

**Decision.**
* **Locks**: DynamoDB conditional write on `LOCK#<instance-id>`, owned by a deployment id, with
  `expires_at` (also the table TTL) so a crashed operator doesn't block forever. Release only
  succeeds if we still own the lock.
* **Batches**: `--max-parallel N` (default 4). Stop at the first batch with a failure. Devices
  that weren't reached are reported as `skipped`.
* **On-device rollback** (every deploy): stage and verify first, without touching the running
  service. Then switch, wait for health, and either commit `state.json` or restart the previous
  image + config.
* **Release rollback** (all-or-nothing): lock **every** device before any change, so a
  conflicting operator aborts the release with zero changes. If any device fails mid-release,
  redeploy the previous versions to every device that already succeeded.

**Tradeoffs.** Rolling back a release re-runs deploys, which can themselves fail (reported in a
separate "rollback" section). Previous artifacts must still exist, so lifecycle rules must not
expire anything a release references. Lock TTL (15 min) must exceed a release's duration.

**In production.** Canary first (deploy to one device, soak, then the rest), maintenance windows
per site, and an "unsafe to interrupt" signal from the robot's scheduler before stopping the
service mid-protocol.
