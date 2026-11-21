"""Render the device-side shell scripts and parse what they print back.

Security model: every value interpolated into a script is first checked against a strict
allow-list regex and then shell-quoted with :func:`shlex.quote`. That double guard means a
malicious tag, version or URL cannot inject shell commands into a device that runs as root.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from importlib import resources

from fleetctl.errors import FleetctlError
from fleetctl.models import ConfigArtifact, DeployedState, ImageSpec

#: Max config zip size, compressed *and* uncompressed (enforced on the device and in validation).
MAX_CONFIG_BYTES = 5 * 1024 * 1024

_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HOST = re.compile(r"^[A-Za-z0-9.-]+(:\d{1,5})?$")
_REPO = re.compile(r"^[a-z0-9]+([._/-][a-z0-9]+)*$")
_URL = re.compile(r"^https?://[^\s'\"`$\\]+$")


class UnsafeValueError(FleetctlError):
    """A value failed the allow-list check and was not sent to a device."""


def _check(name: str, value: str, pattern: re.Pattern[str], *, allow_empty: bool) -> str:
    if value == "" and allow_empty:
        return value
    if not pattern.fullmatch(value):
        raise UnsafeValueError(f"Refusing to send unsafe {name}={value!r} to a device")
    return value


def _load(name: str) -> str:
    return resources.files("fleetctl").joinpath(f"device/{name}").read_text(encoding="utf-8")


@dataclass(frozen=True)
class RegistryEndpoint:
    """Where a device fetches image manifests from.

    Attributes:
        url: Base URL the device connects to (e.g. ``http://floci:4566``).
        host: ``Host`` header to send (the registry hostname from the repository URI).
    """

    url: str
    host: str


def render_deploy(
    *,
    deployment_id: str,
    module_name: str,
    image: ImageSpec | None,
    config: ConfigArtifact | None,
    config_url: str | None,
    registry: RegistryEndpoint | None,
    release: str | None,
    health_timeout_s: int,
) -> str:
    """Build the full deploy script for one device.

    Args:
        deployment_id: Unique id for this deployment (also the health-check token).
        module_name: Device name, e.g. ``arm1``.
        image: Image to deploy, or None to keep the current one.
        config: Config to deploy, or None to keep the current one.
        config_url: Presigned URL for ``config`` (required when ``config`` is set).
        registry: Registry endpoint for ``image`` (required when ``image`` is set).
        release: Release version this deploy belongs to, if any.
        health_timeout_s: Seconds the device waits for the service to become healthy.

    Returns:
        A POSIX shell script.

    Raises:
        UnsafeValueError: If any value fails its allow-list check.
        ValueError: If an image/config is given without its URL/registry.
    """
    if image is not None and registry is None:
        raise ValueError("registry is required when deploying an image")
    if config is not None and (config_url is None or config.sha256 is None):
        raise ValueError("config_url and config.sha256 are required when deploying a config")

    values: list[tuple[str, str, re.Pattern[str]]] = [
        ("DEPLOYMENT_ID", deployment_id, _TOKEN),
        ("MODULE_NAME", module_name, _TOKEN),
        ("RELEASE", release or "", _TOKEN),
        ("IMAGE_REPO", image.repository if image else "", _REPO),
        ("IMAGE_TAG", image.tag if image else "", _TOKEN),
        ("IMAGE_DIGEST", image.digest if image else "", _DIGEST),
        ("IMAGE_SCHEMA", str(image.config_schema) if image else "", _TOKEN),
        ("REGISTRY_URL", registry.url if (image and registry) else "", _URL),
        ("REGISTRY_HOST", registry.host if (image and registry) else "", _HOST),
        ("CONFIG_VERSION", config.version if config else "", _TOKEN),
        ("CONFIG_URL", config_url if config and config_url else "", _URL),
        ("CONFIG_SHA256", (config.sha256 or "") if config else "", _HEX64),
        ("CONFIG_SCHEMA", str(config.schema_version) if config else "", _TOKEN),
        ("HEALTH_TIMEOUT", str(int(health_timeout_s)), _TOKEN),
        ("MAX_CONFIG_BYTES", str(MAX_CONFIG_BYTES), _TOKEN),
    ]
    optional = {"RELEASE"} | (
        {"IMAGE_REPO", "IMAGE_TAG", "IMAGE_DIGEST", "IMAGE_SCHEMA", "REGISTRY_URL", "REGISTRY_HOST"}
        if image is None
        else set()
    )
    if config is None:
        optional |= {"CONFIG_VERSION", "CONFIG_URL", "CONFIG_SHA256", "CONFIG_SCHEMA"}

    header = ["#!/bin/sh", "# --- injected by fleetctl ---"]
    for name, value, pattern in values:
        _check(name, value, pattern, allow_empty=name in optional)
        header.append(f"{name}={shlex.quote(value)}")
    return "\n".join(header) + "\n" + _load("deploy.sh")


def render_read_state() -> str:
    """Script that prints the device's ``state.json`` plus service/health status."""
    return "#!/bin/sh\n" + _load("read_state.sh")


@dataclass(frozen=True)
class DeviceReport:
    """What a device said after a deploy or state probe.

    Attributes:
        status: ``success``, ``failed``, ``rolled_back`` or ``unknown`` (no result line).
        reason: Machine-readable reason (``ok``, ``config_checksum_mismatch``, ...).
        state: The device's ``state.json`` after the command, if it printed one.
        service: ``running`` / ``stopped`` (state probes only).
        health: ``ok`` / ``error:...`` / ``none`` (state probes only).
    """

    status: str
    reason: str
    state: DeployedState | None = None
    service: str | None = None
    health: str | None = None


def _parse_state_block(stdout: str) -> DeployedState | None:
    match = re.search(r"FLEETCTL_STATE_BEGIN\n(.*?)\nFLEETCTL_STATE_END", stdout, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return DeployedState.from_mapping({str(k): str(v) for k, v in data.items()})


def parse_output(stdout: str) -> DeviceReport:
    """Parse the ``FLEETCTL_*`` marker lines a device script printed.

    Args:
        stdout: Standard output of the SSM invocation.

    Returns:
        A :class:`DeviceReport`. If the result line is missing (e.g. the script crashed),
        ``status`` is ``unknown``.
    """
    state = _parse_state_block(stdout)
    status, reason = "unknown", "no_result_line"
    service = health = None
    for line in stdout.splitlines():
        if line.startswith("FLEETCTL_RESULT "):
            try:
                payload = json.loads(line.removeprefix("FLEETCTL_RESULT "))
                status, reason = str(payload["status"]), str(payload["reason"])
            except (json.JSONDecodeError, KeyError, TypeError):
                status, reason = "unknown", "unparseable_result_line"
        elif line.startswith("FLEETCTL_SERVICE "):
            service = line.split(" ", 1)[1].strip()
        elif line.startswith("FLEETCTL_HEALTH "):
            health = line.split(" ", 1)[1].strip()
    return DeviceReport(status=status, reason=reason, state=state, service=service, health=health)
