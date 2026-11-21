# 0003: The device is the source of truth; tags are a cache

**Context.** "Display which versions are deployed on each device" must be both fast and *true*.

**Options.**
* *A central database of what we deployed*: fast, but it records intent, not reality. A
  manual hotfix on the device makes it lie.
* *Ask every device every time*: true, but an SSM round trip per device for every `status`.
* *Both*: the device keeps `state.json` (written only after a healthy start), and fleetctl
  mirrors the device-reported state into EC2 tags after every deploy.

**Decision.** Both. `fleetctl status` reads tags (one API call). `fleetctl status --live` asks
every device and shows **drift** between the device and the tags. The tags are written from what
the device *reports back*, not from what we asked for.

**Tradeoffs.** Tags can go stale if a device changes outside fleetctl (which is exactly what
drift detection reveals). EC2 tags have size and count limits, which are fine for ~10 short
values.

**In production.** Devices could push their state on boot and on change (EventBridge/IoT), and
an alarm could fire on drift.
