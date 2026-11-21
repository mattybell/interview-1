# 0002: Push deployments over SSM Run Command

**Context.** Module servers sit on customer networks behind a router (see the brief's diagram).
We can't assume inbound connectivity, and operators need immediate per-device results.

**Options.**
* *SSH*: needs inbound ports, key distribution and bastions. No.
* *Pull agent* (device polls a desired-state record and reconciles): the most scalable and
  resilient choice. But we'd write, ship and secure an agent, and results become eventually
  consistent, which complicates "deploy and tell me if it worked".
* *SSM Run Command (push)*: the SSM agent already polls **out** to AWS. We get exit codes,
  stdout/stderr, timeouts, IAM authorisation and an audit trail with no custom agent.

**Decision.** Push via SSM `SendCommand` (`AWS-RunShellScript`). The script is generated per
device (see `device_script`) and sent in batches. All commands in a batch are sent first and then
polled together, which gives parallelism without threads.

**Tradeoffs.** An offline device fails the deploy (by design: we want to know). The script
travels in the command parameters (size limits; visible in SSM history). Shell is less pleasant
than Python on the device, but BusyBox `sh` is guaranteed to exist.

**In production.** Ship the deploy script as a versioned **SSM Document** instead of inline
commands. Consider a hybrid: desired state in DynamoDB with an on-device reconciler for
self-healing after reboots, while keeping SSM for operator-initiated actions and probes.
