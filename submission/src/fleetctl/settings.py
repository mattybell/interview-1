"""Runtime configuration, read from ``FLEETCTL_*`` environment variables.

The most important job of this module is :meth:`Settings.assert_safe`: fleetctl is built
against the Floci emulator and must never touch a real AWS account by accident.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlparse

from fleetctl.errors import UnsafeEndpointError

#: Hostnames that are known to be a local emulator rather than real AWS.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "floci", "localhost.floci.io"})

DEFAULTS: dict[str, str] = {
    "FLEETCTL_ENDPOINT_URL": "http://localhost:4566",
    "FLEETCTL_DEVICE_ENDPOINT_URL": "http://floci:4566",
    "FLEETCTL_REGION": "us-east-1",
    "FLEETCTL_BUCKET": "fleet-artifacts",
    "FLEETCTL_TABLE": "fleet-deployments",
    "FLEETCTL_CLUSTER": "cluster-a",
    "FLEETCTL_COMMAND_TIMEOUT": "60",
    "FLEETCTL_HEALTH_TIMEOUT": "15",
}


def is_local_endpoint(url: str | None) -> bool:
    """Return True if ``url`` points at a local emulator.

    Args:
        url: An endpoint URL such as ``http://localhost:4566``. ``None`` means "real AWS".

    Returns:
        True only for http(s) URLs whose host is in :data:`LOCAL_HOSTS` or ends in ``.localhost``.
    """
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"}:
        return False
    return host in LOCAL_HOSTS or host.endswith(".localhost")


@dataclass(frozen=True)
class Settings:
    """Everything fleetctl needs to know about its environment.

    Attributes:
        endpoint_url: AWS endpoint used by the CLI (Floci on the operator's machine).
        device_endpoint_url: Endpoint as seen *from a device*. It is used to presign config URLs
            and to reach the image registry. In real AWS it is the same as the public endpoint.
        region: AWS region.
        bucket: S3 bucket that holds config zips.
        table: DynamoDB table for deploy locks and history.
        cluster: Default cluster to operate on.
        command_timeout_s: How long to wait for a device command to finish.
        health_timeout_s: How long a device waits for the module service to report healthy.
        allow_real_aws: Explicit opt-in to talk to a non-local endpoint.
    """

    endpoint_url: str | None
    device_endpoint_url: str | None
    region: str
    bucket: str
    table: str
    cluster: str
    command_timeout_s: int = 60
    health_timeout_s: int = 15
    allow_real_aws: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **overrides: Any) -> Settings:
        """Build settings from environment variables, falling back to Floci-friendly defaults.

        Args:
            env: Mapping to read from. Defaults to :data:`os.environ`.
            **overrides: Field values that win over the environment (e.g. from CLI flags).
                ``None`` values are ignored so unset CLI options don't clobber the environment.

        Returns:
            A frozen :class:`Settings` instance.
        """
        source = os.environ if env is None else env

        def get(key: str) -> str:
            return source.get(key) or DEFAULTS[key]

        settings = cls(
            endpoint_url=get("FLEETCTL_ENDPOINT_URL"),
            device_endpoint_url=get("FLEETCTL_DEVICE_ENDPOINT_URL"),
            region=get("FLEETCTL_REGION"),
            bucket=get("FLEETCTL_BUCKET"),
            table=get("FLEETCTL_TABLE"),
            cluster=get("FLEETCTL_CLUSTER"),
            command_timeout_s=int(get("FLEETCTL_COMMAND_TIMEOUT")),
            health_timeout_s=int(get("FLEETCTL_HEALTH_TIMEOUT")),
        )
        return replace(settings, **{k: v for k, v in overrides.items() if v is not None})

    def assert_safe(self) -> None:
        """Refuse to run against anything but a local emulator unless explicitly allowed.

        Raises:
            UnsafeEndpointError: If the endpoint is not local and ``allow_real_aws`` is False.
        """
        if self.allow_real_aws:
            return
        for name, url in (
            ("endpoint", self.endpoint_url),
            ("device endpoint", self.device_endpoint_url),
        ):
            if not is_local_endpoint(url):
                raise UnsafeEndpointError(
                    f"Refusing to use {name} {url!r}: it is not a local emulator. "
                    "Pass --allow-real-aws if you really mean to talk to AWS."
                )
