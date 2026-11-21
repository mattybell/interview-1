# 0004: Config zips are versioned per device

**Context.** Every instance of a module type runs the same image, but `arm1` and `arm2` point at
different hardware IPs (from the brief).

**Options.**
* *One zip per module type*, containing a section per instance: fewer artifacts, but a change
  for `arm2` creates a new version for `arm1` too, and every device sees every other device's
  network details.
* *One zip per device*: `configs/<cluster>/<device>/<version>.zip`. Precise rollouts, least
  privilege (a presigned URL exposes one device's config only), simple validation
  (`module.json` must name *this* device).

**Decision.** One per device. The version string is shared across a release (all arm configs
`1.1.0`), and `deploy config 1.1.0 --type arm` resolves each device's own zip.

**Tradeoffs.** More objects (devices × versions) and generation per device, which a templating
step in CI would handle.

**In production.** Generate configs from a source-of-truth inventory (per-site YAML in git) in
CI, sign them, and publish. Never hand-edit zips.
