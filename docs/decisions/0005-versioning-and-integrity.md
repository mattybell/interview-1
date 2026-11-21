# 0005: Semver everywhere, immutable tags, digests and checksums

**Context.** "Identify when new artifacts are available" needs ordering. Deploys need to be
reproducible and tamper-evident.

**Decision.**
* Image tags and config versions are **semver** strings. Ordering uses `packaging.version`, so
  `1.10.0 > 1.9.0`. Pre-releases (`2.0.0-rc.1`) are only offered with `--include-prerelease`.
  Non-version tags such as `latest` are ignored.
* ECR repositories are **IMMUTABLE**: a tag can't be re-pointed (Floci enforces this). fleetctl
  still resolves tag→**digest** at plan time and deploys the digest. The device re-hashes the
  manifest it fetched.
* Configs carry **sha256 / schema-version / module-type** metadata, set at publish time. The
  seed script builds deterministic zips (fixed timestamps), so re-publishing is idempotent and
  a changed file at an existing version is refused.
* Images carry **labels** for module type and required config schema. They're read through the
  standard ECR API (index → platform manifest → config blob), not a sidecar file.

**Tradeoffs.** A publisher who can write both the object and its metadata can still forge a
config. That's addressed by signing (see the security page).

**In production.** Use cosign signatures plus SLSA provenance (Docker already attaches a
provenance attestation), and verify them on the device.
