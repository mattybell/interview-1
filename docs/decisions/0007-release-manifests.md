# 0007: Releases are YAML manifests in git

**Context.** Bonus requirement: deploy validated collections of artifacts together as a unit.

**Decision.** A release is a YAML file (`releases/<cluster>/<version>.yaml`) that pins, per
module type, one image tag (optionally a digest) and one config version per device. It's parsed
by a strict **pydantic** model (`extra="forbid"`, semver validation, no device listed twice).
`release validate` produces a checklist:

1. the release covers *every* device in the cluster and nothing else, and the types match
2. every device is running
3. every image exists, has correct labels, and matches its digest pin
4. every config exists with integrity metadata, and its contents pass inspection
5. every device's image and config agree on the config schema

`release deploy` re-runs validation, then executes atomically (ADR 0006). Devices are tagged
with the release version, so `status` shows which ones match a release.

**Options considered.** Storing releases in S3 or DynamoDB (operational, mutable) vs git
(reviewed, versioned, diffable). Git wins for a change that moves physical robots: a release is
a pull request.

**Tradeoffs.** Manifests reference tags. That's safe only because tags are immutable. The
digest field exists for anyone who wants belt and braces.

**In production.** CI validates the manifest on every PR (`fleetctl release validate` against
staging), signs the merged manifest, and publishes it to S3 for audit.
