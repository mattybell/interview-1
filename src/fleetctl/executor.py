"""Run shell scripts on devices via SSM Run Command.

Why SSM rather than SSH or a pull agent: the SSM agent on a device polls *out* to AWS, so it works
for module servers behind a customer's router with no inbound ports. It also gives us
per-invocation exit codes, stdout/stderr and an audit trail for free. See
``docs/decisions/0002-push-via-ssm.md``.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_ssm import SSMClient

TERMINAL_STATUSES = frozenset({"Success", "Failed", "Cancelled", "TimedOut"})


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one script on one device."""

    instance_id: str
    status: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """True if the command finished successfully with exit code 0."""
        return self.status == "Success" and self.exit_code == 0


class DeviceExecutor(Protocol):
    """Anything that can run a script on several devices concurrently."""

    def run_many(
        self, scripts: Mapping[str, str], *, timeout_s: int, comment: str = ""
    ) -> dict[str, CommandResult]:
        """Run ``scripts[instance_id]`` on each instance; return a result per instance."""
        ...  # pragma: no cover


class SsmExecutor:
    """:class:`DeviceExecutor` backed by SSM ``SendCommand`` / ``GetCommandInvocation``.

    All commands are sent first and then polled together, which gives the parallelism without
    threads.

    Args:
        ssm: SSM client.
        poll_interval_s: Delay between polling rounds.
        sleep: Sleep function (injected in tests).
        clock: Monotonic clock (injected in tests).
    """

    def __init__(
        self,
        ssm: SSMClient,
        *,
        poll_interval_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ssm = ssm
        self._poll = poll_interval_s
        self._sleep = sleep
        self._clock = clock

    def run_many(
        self, scripts: Mapping[str, str], *, timeout_s: int, comment: str = ""
    ) -> dict[str, CommandResult]:
        """Send one script per instance, then wait until all finish or ``timeout_s`` passes.

        Args:
            scripts: Map of instance id to shell script.
            timeout_s: Overall deadline for every command.
            comment: Shown in the SSM console / command history (max 100 chars).

        Returns:
            A :class:`CommandResult` for every instance. A timed-out one has status
            ``TimedOut`` and exit code -1.
        """
        command_ids: dict[str, str] = {}
        results: dict[str, CommandResult] = {}
        for instance_id, script in scripts.items():
            try:
                response = self._ssm.send_command(
                    InstanceIds=[instance_id],
                    DocumentName="AWS-RunShellScript",
                    Parameters={"commands": [script]},
                    TimeoutSeconds=max(30, timeout_s),
                    Comment=comment[:100],
                )
            except ClientError as exc:
                # e.g. the instance is stopped or its agent is offline: fail this device only.
                error = exc.response.get("Error", {})
                results[instance_id] = CommandResult(
                    instance_id,
                    "Undeliverable",
                    -1,
                    stderr=f"{error.get('Code', 'ClientError')}: {error.get('Message', '')}",
                )
                continue
            command_ids[instance_id] = response["Command"]["CommandId"]

        deadline = self._clock() + timeout_s
        while len(results) < len(scripts):
            for instance_id, command_id in command_ids.items():
                if instance_id in results:
                    continue
                result = self._poll_once(instance_id, command_id)
                if result is not None:
                    results[instance_id] = result
            if len(results) == len(scripts):
                break
            if self._clock() >= deadline:
                for instance_id in command_ids.keys() - results.keys():
                    results[instance_id] = CommandResult(
                        instance_id, "TimedOut", -1, stderr="fleetctl gave up waiting"
                    )
                break
            self._sleep(self._poll)
        return results

    def _poll_once(self, instance_id: str, command_id: str) -> CommandResult | None:
        try:
            inv = self._ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "InvocationDoesNotExist":
                return None  # SSM is eventually consistent right after SendCommand
            raise
        if inv["Status"] not in TERMINAL_STATUSES:
            return None
        return CommandResult(
            instance_id=instance_id,
            status=inv["Status"],
            exit_code=inv.get("ResponseCode", -1),
            stdout=inv.get("StandardOutputContent", ""),
            stderr=inv.get("StandardErrorContent", ""),
        )
