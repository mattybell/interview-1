"""Planning, execution (batches, locks, rollback) and releases."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from fleetctl import inventory
from fleetctl.deploy import (
    Deployer,
    DeployPlan,
    PlanItem,
    compatibility_problems,
    new_deployment_id,
    plan_config,
    plan_image,
)
from fleetctl.errors import IncompatibleError, ManifestError, SelectionError
from fleetctl.models import ConfigArtifact, DeployedState, Device, ImageSpec
from fleetctl.releases import load_manifest, plan_release, validate_release
from fleetctl.settings import Settings
from tests.conftest import FakeDevices, Fleet

D = "sha256:" + "1" * 64


def _device(name: str = "arm1", module_type: str = "arm", **state: object) -> Device:
    return Device(
        f"i-{name}", name, module_type, "cluster-a", "running", deployed=DeployedState(**state)
    )  # type: ignore[arg-type]


def _image(tag: str = "1.1.0", schema: int = 1, module_type: str = "arm") -> ImageSpec:
    return ImageSpec(
        module_type, f"module-{module_type}", f"r/module-{module_type}", tag, D, schema
    )


def _config(
    version: str = "1.1.0", schema: int = 1, module_type: str | None = "arm"
) -> ConfigArtifact:
    return ConfigArtifact(
        "cluster-a",
        "arm1",
        version,
        "k",
        sha256="f" * 64,
        schema_version=schema,
        module_type=module_type,
    )


def _deployer(
    fleet: Fleet, devices: FakeDevices, settings: Settings, events: list[str] | None = None
) -> Deployer:
    return Deployer(
        ec2=fleet.clients.ec2,
        store=fleet.store,
        ledger=fleet.ledger,
        executor=devices,
        settings=settings,
        operator="tester",
        on_event=(events.append if events is not None else None),
    )


def _cluster(fleet: Fleet) -> list[Device]:
    return inventory.list_devices(fleet.clients.ec2, "cluster-a")


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "release.yaml"
    path.write_text(text)
    return path


BASELINE = """
apiVersion: fleetctl/v1
kind: Release
cluster: cluster-a
version: 1.0.0
modules:
  arm: {image: 1.0.0, configs: {arm1: 1.0.0, arm2: 1.0.0}}
  incubator: {image: 1.0.0, configs: {incubator1: 1.0.0}}
"""


# ------------------------------------------------------------------------------------ planning
def test_deployment_ids_are_unique_and_sortable() -> None:
    a, b = new_deployment_id(), new_deployment_id()
    assert a != b
    assert a.startswith("dep-")


def test_plan_item_change_detection() -> None:
    dev = _device(image_digest=D, config_version="1.1.0", config_sha256="f" * 64, release="1")
    assert PlanItem(dev, image=_image(), config=_config()).is_noop
    assert not PlanItem(dev, image=_image(), config=_config(), release="2").is_noop
    assert PlanItem(dev, config=replace(_config(), sha256="0" * 64)).config_changes
    assert not PlanItem(dev).image_changes


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (PlanItem(_device(image_schema=1, config_schema=1), image=_image()), None),
        (
            PlanItem(_device(image_schema=1, config_schema=1), image=_image(schema=2)),
            "needs config schema 2",
        ),
        (
            PlanItem(_device(image_schema=2, config_schema=2), config=_config(schema=1)),
            "has schema 1",
        ),
        (PlanItem(_device(), image=_image()), "deploy a release first"),
        (PlanItem(_device(), image=_image(), config=_config()), None),
        (
            PlanItem(_device(), image=_image(module_type="fluid"), config=_config()),
            "image is for fluid",
        ),
        (
            PlanItem(_device(), image=_image(), config=_config(module_type="fluid")),
            "for a fluid module",
        ),
    ],
)
def test_compatibility_problems(item: PlanItem, expected: str | None) -> None:
    problems = compatibility_problems([item])
    if expected is None:
        assert problems == []
    else:
        assert any(expected in p for p in problems), problems


def test_plan_image_validates_type_and_schema() -> None:
    ok = plan_image([_device(image_schema=1, config_schema=1)], _image())
    assert ok.kind == "image"
    assert len(ok.changes) == 1
    with pytest.raises(SelectionError, match="not deployable to inc1"):
        plan_image([_device("inc1", "incubator")], _image())
    with pytest.raises(IncompatibleError):
        plan_image([_device(image_schema=1, config_schema=1)], _image(schema=2))


def test_plan_config_requires_a_config_per_device_and_one_cluster() -> None:
    dev = _device(image_schema=1, config_schema=1)
    assert plan_config([dev], {"arm1": _config()}).kind == "config"
    with pytest.raises(SelectionError, match="No config"):
        plan_config([dev], {})
    with pytest.raises(IncompatibleError):
        plan_config([dev], {"arm1": _config(schema=2)})
    other = replace(_device("arm2", image_schema=1, config_schema=1), cluster="cluster-b")
    with pytest.raises(SelectionError, match="exactly one cluster"):
        plan_config([dev, other], {"arm1": _config(), "arm2": _config()})


# ------------------------------------------------------------------------------------ execution
def _bootstrap(fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path) -> None:
    validation = validate_release(
        load_manifest(_write(tmp_path, BASELINE)), _cluster(fleet), fleet.store
    )
    assert validation.ok, validation.checks
    report = _deployer(fleet, devices, settings).execute(plan_release(validation), atomic=True)
    assert report.ok


def test_release_bootstrap_then_image_deploy_updates_tags_and_history(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    by_name = {d.name: d for d in _cluster(fleet)}
    assert by_name["arm1"].deployed.release == "1.0.0"
    assert by_name["arm1"].deployed.config_schema == 1

    fleet.push_image("arm", "1.1.0")
    events: list[str] = []
    plan = plan_image([by_name["arm1"], by_name["arm2"]], fleet.store.resolve_image("arm", "1.1.0"))
    report = _deployer(fleet, devices, settings, events).execute(plan, max_parallel=1)
    assert report.ok
    assert [o.status for o in report.outcomes] == ["success", "success"]
    assert events[0] == "batch: arm1"
    # the device script was told to keep the config
    assert "CONFIG_VERSION=''" in devices.scripts[by_name["arm1"].instance_id][-1]
    after = {d.name: d.deployed for d in _cluster(fleet)}
    assert after["arm1"].image_tag == "1.1.0"
    assert after["arm1"].config_version == "1.0.0"
    assert after["arm1"].release is None  # left the release by deploying a single artifact
    history = fleet.ledger.history("cluster-a", device="arm1")
    assert history[0].image_from == "1.0.0"
    assert history[0].image_to == "1.1.0"
    assert history[0].operator == "tester"
    # nothing left locked
    assert fleet.ledger.lock_holder(by_name["arm1"].instance_id) is None


def test_noop_devices_are_not_touched(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    arm1 = next(d for d in _cluster(fleet) if d.name == "arm1")
    calls = len(devices.scripts[arm1.instance_id])
    plan = plan_image([arm1], fleet.store.resolve_image("arm", "1.0.0"))
    report = _deployer(fleet, devices, settings).execute(plan)
    assert [o.status for o in report.outcomes] == ["unchanged"]
    assert len(devices.scripts[arm1.instance_id]) == calls


def test_stops_after_failing_batch_and_reports_device_rollback(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.put_config("cluster-a", "arm1", "1.1.0", module_type="arm")
    fleet.put_config("cluster-a", "arm2", "1.1.0", module_type="arm")
    arm1, arm2 = (d for d in _cluster(fleet) if d.module_type == "arm")
    devices.failures[arm1.instance_id] = "unhealthy"
    configs = {
        d.name: fleet.store.resolve_config("cluster-a", d.name, "1.1.0") for d in (arm1, arm2)
    }
    report = _deployer(fleet, devices, settings).execute(
        plan_config([arm1, arm2], configs), max_parallel=1
    )
    assert not report.ok
    assert [(o.device.name, o.status) for o in report.outcomes] == [
        ("arm1", "rolled_back"),
        ("arm2", "skipped"),
    ]
    assert report.outcomes[0].reason == "hardware_section_missing"
    assert fleet.ledger.history("cluster-a", device="arm1")[0].status == "rolled_back"


@pytest.mark.parametrize("mode", ["timeout", "garbage", "fail"])
def test_device_failures_are_reported(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path, mode: str
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.push_image("incubator", "1.1.0")
    inc = next(d for d in _cluster(fleet) if d.name == "incubator1")
    devices.failures[inc.instance_id] = mode
    plan = plan_image([inc], fleet.store.resolve_image("incubator", "1.1.0"))
    report = _deployer(fleet, devices, settings).execute(plan)
    assert report.outcomes[0].status == "failed"
    assert report.outcomes[0].reason


def test_locked_and_stopped_devices_are_not_deployed(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.push_image("arm", "1.1.0")
    arm1, arm2 = (d for d in _cluster(fleet) if d.module_type == "arm")
    fleet.ledger.acquire(arm1.instance_id, deployment_id="dep-other", operator="alice")
    stopped = replace(arm2, ec2_state="stopped")
    plan = plan_image([arm1, stopped], fleet.store.resolve_image("arm", "1.1.0"))
    report = _deployer(fleet, devices, settings).execute(plan)
    assert [(o.status, o.reason[:20]) for o in report.outcomes] == [
        ("locked", f"{arm1.instance_id} is locked by"[:20]),
        ("failed", "device is stopped"),
    ]
    assert fleet.ledger.lock_holder(arm1.instance_id) == "dep-other (alice)"


def test_atomic_release_aborts_before_any_change_when_a_device_is_locked(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.push_image("arm", "1.1.0")
    fleet.push_image("incubator", "1.1.0")
    cluster = _cluster(fleet)
    inc = next(d for d in cluster if d.name == "incubator1")
    fleet.ledger.acquire(inc.instance_id, deployment_id="dep-other", operator="alice")
    before = sum(len(s) for s in devices.scripts.values())
    validation = validate_release(
        load_manifest(_write(tmp_path, BASELINE.replace("image: 1.0.0", "image: 1.1.0"))),
        cluster,
        fleet.store,
    )
    report = _deployer(fleet, devices, settings).execute(plan_release(validation), atomic=True)
    assert sorted(o.status for o in report.outcomes) == ["locked", "skipped", "skipped"]
    assert sum(len(s) for s in devices.scripts.values()) == before  # nothing was sent
    arm1 = next(d for d in cluster if d.name == "arm1")
    assert fleet.ledger.lock_holder(arm1.instance_id) is None  # our locks were released


def test_atomic_release_rolls_back_succeeded_devices(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.push_image("arm", "1.1.0")
    fleet.push_image("incubator", "1.1.0")
    cluster = _cluster(fleet)
    inc = next(d for d in cluster if d.name == "incubator1")
    devices.failures[inc.instance_id] = "timeout"
    validation = validate_release(
        load_manifest(
            _write(
                tmp_path,
                BASELINE.replace("image: 1.0.0", "image: 1.1.0").replace(
                    "version: 1.0.0", "version: 1.1.0"
                ),
            )
        ),
        cluster,
        fleet.store,
    )
    report = _deployer(fleet, devices, settings).execute(
        plan_release(validation), max_parallel=2, atomic=True
    )
    assert not report.ok
    assert [(o.device.name, o.status) for o in report.outcomes] == [
        ("arm1", "rolled_back"),
        ("arm2", "rolled_back"),
        ("incubator1", "failed"),
    ]
    assert all(o.status == "success" for o in report.rollback)
    assert report.outcomes[0].state is not None
    assert report.outcomes[0].state.image_tag == "1.0.0"
    after = {d.name: d.deployed for d in _cluster(fleet)}
    assert after["arm1"].image_tag == "1.0.0"
    assert after["arm1"].release == "1.0.0"
    kinds = {e.kind for e in fleet.ledger.history("cluster-a", device="arm1")}
    assert "rollback" in kinds


def test_rollback_without_previous_version(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    cluster = _cluster(fleet)  # never deployed: nothing to roll back to
    inc = next(d for d in cluster if d.name == "incubator1")
    devices.failures[inc.instance_id] = "fail"
    validation = validate_release(load_manifest(_write(tmp_path, BASELINE)), cluster, fleet.store)
    report = _deployer(fleet, devices, settings).execute(
        plan_release(validation), max_parallel=2, atomic=True
    )
    assert {o.reason for o in report.rollback} == {"no previous version to roll back to"}


def test_rollback_when_previous_artifact_disappeared(
    fleet: Fleet, devices: FakeDevices, settings: Settings, tmp_path: Path
) -> None:
    _bootstrap(fleet, devices, settings, tmp_path)
    fleet.push_image("arm", "1.1.0")
    fleet.push_image("incubator", "1.1.0")
    for module_type, name in (("arm", "arm1"), ("arm", "arm2"), ("incubator", "incubator1")):
        fleet.put_config("cluster-a", name, "1.1.0", module_type=module_type)
    # arm1's previous config vanishes (e.g. deleted by a lifecycle rule)
    fleet.clients.s3.delete_object(Bucket="fleet-artifacts", Key="configs/cluster-a/arm1/1.0.0.zip")
    cluster = _cluster(fleet)
    devices.failures[next(d for d in cluster if d.name == "incubator1").instance_id] = "fail"
    validation = validate_release(
        load_manifest(_write(tmp_path, BASELINE.replace(": 1.0.0", ": 1.1.0"))),
        cluster,
        fleet.store,
    )
    report = _deployer(fleet, devices, settings).execute(plan_release(validation), atomic=True)
    reasons = {o.device.name: o.reason for o in report.rollback}
    assert "not found" in reasons["arm1"]
    assert {o.device.name: o.status for o in report.outcomes}["arm2"] == "rolled_back"


def test_registry_endpoint_for_real_aws(
    fleet: Fleet, devices: FakeDevices, settings: Settings
) -> None:
    deployer = _deployer(fleet, devices, replace(settings, device_endpoint_url=None))
    endpoint = deployer._registry_for(_image())
    assert endpoint.url == "https://r"
    assert endpoint.host == "r"


def test_plan_with_no_changes_executes_nothing(
    fleet: Fleet, devices: FakeDevices, settings: Settings
) -> None:
    plan = DeployPlan("dep-x", "cluster-a", "image", ())
    assert _deployer(fleet, devices, settings).execute(plan).ok


# ------------------------------------------------------------------------------------ releases
def test_load_manifest_errors(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="Cannot read"):
        load_manifest(tmp_path / "missing.yaml")
    with pytest.raises(ManifestError, match="Cannot read"):
        load_manifest(_write(tmp_path, "a: [unclosed"))
    with pytest.raises(ManifestError, match="apiVersion"):
        load_manifest(_write(tmp_path, BASELINE.replace("fleetctl/v1", "v2")))
    with pytest.raises(ManifestError, match="not a valid version"):
        load_manifest(_write(tmp_path, BASELINE.replace("image: 1.0.0", "image: latest", 1)))
    with pytest.raises(ManifestError, match="not a valid version"):
        load_manifest(_write(tmp_path, BASELINE.replace("version: 1.0.0", "version: one")))
    with pytest.raises(ManifestError, match="not a valid version"):
        load_manifest(_write(tmp_path, BASELINE.replace("arm2: 1.0.0", "arm2: x")))
    with pytest.raises(ManifestError, match="listed under both"):
        load_manifest(_write(tmp_path, BASELINE.replace("incubator1: 1.0.0", "arm1: 1.0.0")))
    with pytest.raises(ManifestError, match="<root>"):
        load_manifest(_write(tmp_path, "just a string"))


def test_validate_release_reports_every_problem(fleet: Fleet, tmp_path: Path) -> None:
    fleet.add_device("cluster-a", "centrifuge", "centrifuge1")
    fleet.push_image("arm", "2.0.0", schema=2)
    fleet.put_config(
        "cluster-a", "incubator1", "1.1.0", module_type="incubator", doc={"module_name": "x"}
    )
    text = BASELINE.replace(
        "arm: {image: 1.0.0, configs: {arm1: 1.0.0, arm2: 1.0.0}}",
        "arm: {image: 2.0.0, configs: {arm1: 1.0.0, ghost1: 1.0.0}}",
    )
    text = text.replace(
        "incubator: {image: 1.0.0, configs: {incubator1: 1.0.0}}",
        "incubator: {image: 9.9.9, configs: {incubator1: 1.1.0, arm2: 1.0.0}}",
    )
    cluster = _cluster(fleet)
    cluster = [replace(d, ec2_state="stopped") if d.name == "arm1" else d for d in cluster]
    validation = validate_release(load_manifest(_write(tmp_path, text)), cluster, fleet.store)
    failed = {c.name: c.detail for c in validation.checks if not c.ok}
    assert not validation.ok
    assert failed["every device covered"] == "centrifuge1"
    assert failed["no unknown devices"] == "ghost1"
    assert failed["device types match"] == "arm2"
    assert failed["devices running"] == "arm1 (stopped)"
    assert "not found" in failed["image incubator:9.9.9"]
    assert "not found" in failed["config ghost1@1.0.0"]
    assert "is for 'x'" in failed["config incubator1@1.1.0"]
    assert "needs config schema 2" in failed["compatible arm1"]
    with pytest.raises(ManifestError, match="failed validation"):
        plan_release(validation)


def test_validate_release_digest_pin(fleet: Fleet, tmp_path: Path) -> None:
    digest = fleet.store.resolve_image("arm", "1.0.0").digest
    good = BASELINE.replace("arm: {image: 1.0.0,", f'arm: {{image: 1.0.0, digest: "{digest}",')
    assert validate_release(load_manifest(_write(tmp_path, good)), _cluster(fleet), fleet.store).ok
    bad = BASELINE.replace(
        "arm: {image: 1.0.0,", f'arm: {{image: 1.0.0, digest: "sha256:{"0" * 64}",'
    )
    validation = validate_release(
        load_manifest(_write(tmp_path, bad)), _cluster(fleet), fleet.store
    )
    assert any("manifest pins" in c.detail for c in validation.checks if not c.ok)
