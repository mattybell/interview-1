"""Inventory (EC2 tags), ledger (DynamoDB locks/history) and the SSM executor."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from fleetctl import inventory
from fleetctl.errors import LockError, SelectionError
from fleetctl.executor import CommandResult, SsmExecutor
from fleetctl.ledger import HistoryEntry, Ledger
from fleetctl.models import DeployedState
from tests.conftest import FakeDevices, Fleet


# ------------------------------------------------------------------------------------ inventory
def test_list_devices_filters_by_cluster_and_sorts_naturally(fleet: Fleet) -> None:
    fleet.add_device("cluster-a", "arm", "arm10")
    fleet.add_device("cluster-b", "arm", "arm1")
    names = [d.name for d in inventory.list_devices(fleet.clients.ec2, "cluster-a")]
    assert names == ["arm1", "arm2", "arm10", "incubator1"]
    assert len(inventory.list_devices(fleet.clients.ec2)) == 5


def test_record_state_writes_and_clears_tags(fleet: Fleet) -> None:
    device = inventory.list_devices(fleet.clients.ec2, "cluster-a")[0]
    inventory.record_state(
        fleet.clients.ec2, device, DeployedState(image_tag="1.0.0", release="1.0.0")
    )
    assert inventory.list_devices(fleet.clients.ec2, "cluster-a")[0].deployed.release == "1.0.0"
    inventory.record_state(fleet.clients.ec2, device, DeployedState(image_tag="1.1.0"))
    after = inventory.list_devices(fleet.clients.ec2, "cluster-a")[0].deployed
    assert (after.image_tag, after.release) == ("1.1.0", None)


def test_select_devices(fleet: Fleet) -> None:
    devices = inventory.list_devices(fleet.clients.ec2, "cluster-a")
    assert [d.name for d in inventory.select_devices(devices, names=["arm2", " "])] == ["arm2"]
    assert len(inventory.select_devices(devices, module_type="arm")) == 2
    assert len(inventory.select_devices(devices, select_all=True)) == 3
    with pytest.raises(SelectionError, match="exactly one"):
        inventory.select_devices(devices)
    with pytest.raises(SelectionError, match="exactly one"):
        inventory.select_devices(devices, names=["arm1"], select_all=True)
    with pytest.raises(SelectionError, match="Unknown device"):
        inventory.select_devices(devices, names=["arm9"])
    with pytest.raises(SelectionError, match="matched no devices"):
        inventory.select_devices(devices, module_type="centrifuge")


def test_probe_devices_reports_drift_and_unreachable(fleet: Fleet, devices: FakeDevices) -> None:
    fleet_devices = inventory.list_devices(fleet.clients.ec2, "cluster-a")
    arm1, arm2, inc1 = fleet_devices
    devices.state[arm1.instance_id] = {"image_digest": "sha256:a", "config_version": "1.0.0"}
    devices.failures[inc1.instance_id] = "timeout"
    tagged = [
        replace(arm1, deployed=DeployedState(image_digest="sha256:a", config_version="1.0.0")),
        replace(arm2, deployed=DeployedState(image_digest="sha256:b")),
        inc1,
        replace(inc1, name="stopped1", instance_id="i-stopped", ec2_state="stopped"),
    ]
    live = {ls.device.name: ls for ls in inventory.probe_devices(devices, tagged)}
    assert live["arm1"].reachable
    assert live["arm1"].drift == []
    assert live["arm1"].report is not None
    assert live["arm1"].report.health == "ok"
    assert any("image_digest" in d for d in live["arm2"].drift)
    assert not live["incubator1"].reachable
    assert not live["stopped1"].reachable


# ------------------------------------------------------------------------------------ ledger
def test_lock_is_exclusive_until_released(fleet: Fleet) -> None:
    ledger = fleet.ledger
    ledger.acquire("i-1", deployment_id="dep-a", operator="alice")
    with pytest.raises(LockError, match=r"dep-a \(alice\)"):
        ledger.acquire("i-1", deployment_id="dep-b", operator="bob")
    ledger.release("i-1", deployment_id="dep-b")  # not the owner: no-op
    assert ledger.lock_holder("i-1") == "dep-a (alice)"
    ledger.release("i-1", deployment_id="dep-a")
    assert ledger.lock_holder("i-1") is None
    ledger.acquire("i-1", deployment_id="dep-b", operator="bob")


def test_expired_lock_can_be_taken_over(fleet: Fleet) -> None:
    now = [1_000.0]
    ledger = Ledger(fleet.clients.dynamodb, "fleet-deployments", clock=lambda: now[0])
    ledger.acquire("i-1", deployment_id="dep-a", operator="alice", ttl_s=10)
    now[0] += 11
    ledger.acquire("i-1", deployment_id="dep-b", operator="bob")
    assert ledger.lock_holder("i-1") == "dep-b (bob)"


def test_history_newest_first_with_filter_and_limit(fleet: Fleet) -> None:
    for n, device in enumerate(["arm1", "arm2", "arm1"]):
        fleet.ledger.record(
            HistoryEntry(
                timestamp=f"2026-11-21T00:00:0{n}Z",
                deployment_id=f"dep-{n}",
                cluster="cluster-a",
                device=device,
                kind="image",
                status="success",
                reason="ok",
                operator="me",
                image_to="1.1.0",
            )
        )
    entries = fleet.ledger.history("cluster-a")
    assert [e.deployment_id for e in entries] == ["dep-2", "dep-1", "dep-0"]
    assert [e.deployment_id for e in fleet.ledger.history("cluster-a", device="arm1")] == [
        "dep-2",
        "dep-0",
    ]
    assert len(fleet.ledger.history("cluster-a", limit=1)) == 1
    assert fleet.ledger.history("cluster-b") == []


# ------------------------------------------------------------------------------------ executor
def _stubbed_ssm() -> tuple[Any, Stubber]:
    ssm = boto3.client("ssm", region_name="us-east-1")
    return ssm, Stubber(ssm)


def _send_ok(stub: Stubber, iid: str, cid: str) -> None:
    stub.add_response(
        "send_command", {"Command": {"CommandId": cid}}, {**_ANY_SEND, "InstanceIds": [iid]}
    )


CMD_ID = "11111111-2222-3333-4444-555555555555"

_ANY_SEND = {
    "DocumentName": "AWS-RunShellScript",
    "Parameters": {"commands": ["echo hi"]},
    "TimeoutSeconds": 30,
    "Comment": "c",
}


def test_executor_polls_until_done_and_retries_eventual_consistency() -> None:
    ssm, stub = _stubbed_ssm()
    _send_ok(stub, "i-1", CMD_ID)
    stub.add_client_error("get_command_invocation", service_error_code="InvocationDoesNotExist")
    stub.add_response("get_command_invocation", {"Status": "InProgress"})
    stub.add_response(
        "get_command_invocation",
        {
            "Status": "Success",
            "ResponseCode": 0,
            "StandardOutputContent": "hi",
            "StandardErrorContent": "",
        },
    )
    sleeps: list[float] = []
    with stub:
        results = SsmExecutor(ssm, sleep=sleeps.append).run_many(
            {"i-1": "echo hi"}, timeout_s=10, comment="c"
        )
    assert results["i-1"] == CommandResult("i-1", "Success", 0, "hi", "")
    assert results["i-1"].ok
    assert len(sleeps) == 2


def test_executor_times_out_and_marks_undeliverable() -> None:
    ssm, stub = _stubbed_ssm()
    _send_ok(stub, "i-1", CMD_ID)
    stub.add_client_error(
        "send_command", service_error_code="InvalidInstanceId", service_message="offline"
    )
    stub.add_response("get_command_invocation", {"Status": "InProgress"})
    clock = iter([0.0, 100.0])
    with stub:
        results = SsmExecutor(ssm, sleep=lambda _s: None, clock=lambda: next(clock)).run_many(
            {"i-1": "echo hi", "i-2": "echo hi"}, timeout_s=5, comment="c"
        )
    assert results["i-1"].status == "TimedOut"
    assert results["i-2"].status == "Undeliverable"
    assert "InvalidInstanceId" in results["i-2"].stderr
    assert not results["i-2"].ok


def test_executor_propagates_unexpected_errors() -> None:
    ssm, stub = _stubbed_ssm()
    _send_ok(stub, "i-1", CMD_ID)
    stub.add_client_error("get_command_invocation", service_error_code="AccessDenied")
    with stub, pytest.raises(Exception, match="AccessDenied"):
        SsmExecutor(ssm, sleep=lambda _s: None).run_many(
            {"i-1": "echo hi"}, timeout_s=5, comment="c"
        )
