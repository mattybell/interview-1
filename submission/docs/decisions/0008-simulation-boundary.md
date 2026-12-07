# 0008: What is real and what is simulated in Floci

**Context.** Floci EC2 instances are real Alpine containers, but they have no Docker daemon, so
a module service container can't actually run on them.

**Decision.** Simulate **only** the container runtime step. Everything else is real:
* SSM Run Command executes the real `deploy.sh` inside the instance.
* The config is downloaded through a real presigned S3 URL and checked with a real sha256.
* The image manifest is fetched **by digest** from the real ECR registry and re-hashed.
* The "module service" is a small process started by the script. It validates its config the
  way the real service would (schema, device name, hardware section) and writes a heartbeat
  that the health check reads.

The module service image itself (`module_services/Dockerfile`) is real and runnable with
`docker run`. It's pushed to ECR and its labels drive compatibility checks.

**Tradeoffs.** We don't exercise image layer downloads or container restart policies, and a
rebooted instance doesn't restart the stub service (`status --live` shows this as
`stopped/none`).

**In production.** Step 3 of `deploy.sh` becomes `docker pull repo@digest`, then `docker run`
with the config dir mounted read-only and `--restart unless-stopped`. The health check queries
the service's `/healthz`.
