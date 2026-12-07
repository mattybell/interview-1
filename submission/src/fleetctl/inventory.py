"""Device inventory: which module servers exist, and what they run.

Devices are EC2 instances tagged ``Cluster``, ``ModuleType`` and ``ModuleName`` by Terraform.
After every successful deploy, fleetctl mirrors the device's state into ``fleetctl:*`` tags.
That makes ``fleetctl status`` a single ``DescribeInstances`` call. The device itself remains the
source of truth (``/opt/module/state.json``); ``status --live`` reads it and flags any drift.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fleetctl.device_script import DeviceReport, parse_output, render_read_state
from fleetctl.errors import SelectionError
from fleetctl.models import (
    STATE_TAGS,
    TAG_CLUSTER,
    TAG_MODULE_NAME,
    TAG_MODULE_TYPE,
    DeployedState,
    Device,
)

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ec2.type_defs import FilterTypeDef, TagTypeDef

    from fleetctl.executor import DeviceExecutor

_ACTIVE_STATES = ["pending", "running", "stopping", "stopped"]


def natural_key(name: str) -> tuple[str, int]:
    """Sort ``arm2`` before ``arm10``."""
    match = re.match(r"^(.*?)(\d+)$", name)
    return (match.group(1), int(match.group(2))) if match else (name, 0)


def list_devices(ec2: EC2Client, cluster: str | None = None) -> list[Device]:
    """List every (non-terminated) device, optionally for one cluster.

    Args:
        ec2: EC2 client.
        cluster: Cluster id to filter on, or None for all clusters.

    Returns:
        Devices sorted by cluster, module type, then natural name order.
    """
    filters: list[FilterTypeDef] = [
        {"Name": "tag-key", "Values": [TAG_MODULE_NAME]},
        {"Name": "instance-state-name", "Values": _ACTIVE_STATES},
    ]
    if cluster:
        filters.append({"Name": f"tag:{TAG_CLUSTER}", "Values": [cluster]})

    devices: list[Device] = []
    for page in ec2.get_paginator("describe_instances").paginate(Filters=filters):
        for reservation in page["Reservations"]:
            for inst in reservation["Instances"]:
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                state_values = {
                    field: tags[tag] for field, tag in STATE_TAGS.items() if tag in tags
                }
                devices.append(
                    Device(
                        instance_id=inst["InstanceId"],
                        name=tags.get(TAG_MODULE_NAME, inst["InstanceId"]),
                        module_type=tags.get(TAG_MODULE_TYPE, "unknown"),
                        cluster=tags.get(TAG_CLUSTER, "unknown"),
                        ec2_state=inst["State"]["Name"],
                        private_ip=inst.get("PrivateIpAddress"),
                        deployed=DeployedState.from_mapping(state_values),
                    )
                )
    return sorted(devices, key=lambda d: (d.cluster, d.module_type, natural_key(d.name)))


def select_devices(
    devices: Sequence[Device],
    *,
    names: Iterable[str] | None = None,
    module_type: str | None = None,
    select_all: bool = False,
) -> list[Device]:
    """Pick deploy targets from a cluster's devices.

    Exactly one way of selecting must be used, so a typo can never silently widen a deploy.

    Args:
        devices: Candidate devices (already filtered to one cluster).
        names: Explicit device names (``arm1``, ``arm2``).
        module_type: Every device of this type.
        select_all: Every device.

    Returns:
        The selected devices, in inventory order.

    Raises:
        SelectionError: No selector, several selectors, unknown names, or an empty result.
    """
    wanted = [n.strip() for n in names or [] if n.strip()]
    used = sum([bool(wanted), module_type is not None, select_all])
    if used != 1:
        raise SelectionError("Choose exactly one of --to NAMES, --type TYPE or --all")

    if wanted:
        by_name = {d.name: d for d in devices}
        unknown = [n for n in wanted if n not in by_name]
        if unknown:
            raise SelectionError(
                f"Unknown device(s): {', '.join(unknown)}. Known: {', '.join(by_name) or 'none'}"
            )
        selected = [d for d in devices if d.name in set(wanted)]
    elif module_type is not None:
        selected = [d for d in devices if d.module_type == module_type]
    else:
        selected = list(devices)

    if not selected:
        raise SelectionError("Selection matched no devices")
    return selected


@dataclass(frozen=True)
class LiveState:
    """What a device reports about itself, compared with its cached tags."""

    device: Device
    reachable: bool
    report: DeviceReport | None
    drift: list[str]


def probe_devices(
    executor: DeviceExecutor, devices: Sequence[Device], *, timeout_s: int = 30
) -> list[LiveState]:
    """Ask each device what it runs (``state.json`` + service health) and detect drift.

    Drift means the device's own state differs from the ``fleetctl:*`` tags. That happens when
    someone changed the device outside fleetctl, or a deploy crashed between steps.

    Args:
        executor: Runs the read-only probe script.
        devices: Devices to probe.
        timeout_s: Overall timeout.

    Returns:
        One :class:`LiveState` per device, in input order.
    """
    running = [d for d in devices if d.ec2_state == "running"]
    script = render_read_state()
    results = executor.run_many(
        {d.instance_id: script for d in running}, timeout_s=timeout_s, comment="fleetctl status"
    )
    live: list[LiveState] = []
    for device in devices:
        result = results.get(device.instance_id)
        if result is None or not result.ok:
            live.append(LiveState(device, reachable=False, report=None, drift=[]))
            continue
        report = parse_output(result.stdout)
        actual = report.state or DeployedState()
        drift = [
            f"{field}: tag={getattr(device.deployed, field)} device={getattr(actual, field)}"
            for field in ("image_digest", "config_version", "config_sha256")
            if getattr(device.deployed, field) != getattr(actual, field)
        ]
        live.append(LiveState(device, reachable=True, report=report, drift=drift))
    return live


def record_state(ec2: EC2Client, device: Device, state: DeployedState) -> None:
    """Mirror a device's new state into its ``fleetctl:*`` EC2 tags.

    Args:
        ec2: EC2 client.
        device: The device that was deployed to.
        state: Its state after the deploy.
    """
    values = state.to_mapping()
    tags: list[TagTypeDef] = [{"Key": STATE_TAGS[k], "Value": v} for k, v in values.items()]
    stale: list[TagTypeDef] = [{"Key": t} for f, t in STATE_TAGS.items() if f not in values]
    if tags:
        ec2.create_tags(Resources=[device.instance_id], Tags=tags)
    if stale:
        ec2.delete_tags(Resources=[device.instance_id], Tags=stale)
