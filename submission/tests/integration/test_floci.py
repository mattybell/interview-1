"""End-to-end tests against a running Floci (``make floci-up infra-up seed seed-updates``).

These exercise what unit tests can't: the real ``deploy.sh`` running inside real instance
containers over real SSM Run Command, with real registry and S3 downloads. They use
**cluster-b** so they never disturb the cluster-a demo, and restore it to release 1.0.0 after
each test.
"""

from __future__ import annotations

import hashlib
import json
import urllib.request
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from fleetctl import inventory
from fleetctl.artifacts import ArtifactStore, config_key
from fleetctl.aws import AwsClients
from fleetctl.deploy import Deployer, plan_config, plan_image
from fleetctl.executor import CommandResult, DeviceExecutor, SsmExecutor
from fleetctl.ledger import Ledger
from fleetctl.models import Device
from fleetctl.releases import load_manifest, plan_release, validate_release
from fleetctl.settings import Settings
from tests.conftest import make_zip

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "releases" / "cluster-b" / "1.0.0.yaml"
CLUSTER = "cluster-b"


def _floci_up(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/_floci/health", timeout=2) as response:  # noqa: S310
            return bool(response.status == 200)
    except OSError:
        return False


class Env:
    """Real clients and services wired to Floci."""

    def __init__(self) -> None:
        self.settings = Settings.from_env(cluster=CLUSTER, command_timeout_s=30)
        self.clients = AwsClients.from_settings(self.settings)
        c = self.clients
        self.store = ArtifactStore(c.ecr, c.s3, c.s3_device, self.settings.bucket)
        self.ledger = Ledger(c.dynamodb, self.settings.table)

    def devices(self) -> list[Device]:
        return inventory.list_devices(self.clients.ec2, CLUSTER)

    def device(self, name: str) -> Device:
        return next(d for d in self.devices() if d.name == name)

    def deployer(self, executor: DeviceExecutor | None = None) -> Deployer:
        return Deployer(
            ec2=self.clients.ec2,
            store=self.store,
            ledger=self.ledger,
            executor=executor or SsmExecutor(self.clients.ssm, poll_interval_s=0.5),
            settings=self.settings,
            operator="integration-tests",
        )

    def deploy_release(self, path: Path, executor: DeviceExecutor | None = None):  # type: ignore[no-untyped-def]
        validation = validate_release(load_manifest(path), self.devices(), self.store)
        assert validation.ok, [c for c in validation.checks if not c.ok]
        return self.deployer(executor).execute(plan_release(validation), atomic=True)


@pytest.fixture
def env() -> Iterator[Env]:
    settings = Settings.from_env()
    if not _floci_up(settings.endpoint_url or ""):
        pytest.skip("Floci is not running (make floci-up)")
    environment = Env()
    if not environment.devices():
        pytest.skip("cluster-b not provisioned (make infra-up seed)")
    environment.deploy_release(BASELINE)
    yield environment
    environment.deploy_release(BASELINE)  # leave cluster-b as we found it


def test_baseline_is_reported_by_the_devices_themselves(env: Env) -> None:
    live = inventory.probe_devices(SsmExecutor(env.clients.ssm, poll_interval_s=0.5), env.devices())
    for state in live:
        assert state.reachable, state.device.name
        assert state.report is not None
        assert state.report.service == "running"
        assert state.report.health == "ok"
        assert state.drift == []
        assert state.report.state is not None
        assert state.report.state.release == "1.0.0"


def test_image_deploy_verifies_digest_and_switches_service(env: Env) -> None:
    try:
        image = env.store.resolve_image("arm", "1.1.0")
    except Exception:
        pytest.skip("arm:1.1.0 not published (make seed-updates)")
    arm1 = env.device("arm1")
    report = env.deployer().execute(plan_image([arm1], image))
    assert report.ok, report.outcomes
    after = env.device("arm1").deployed
    assert after.image_digest == image.digest
    assert after.config_version == "1.0.0"  # config kept
    assert after.release is None


def test_device_rejects_tampered_config_and_keeps_running(env: Env) -> None:
    incubator1 = env.device("incubator1")
    version = "1.0.1-rc.999"
    key = config_key(CLUSTER, "incubator1", version)
    data = make_zip({"module.json": json.dumps({"module_name": "incubator1"})})
    env.clients.s3.put_object(
        Bucket=env.settings.bucket,
        Key=key,
        Body=data,
        Metadata={
            "sha256": hashlib.sha256(b"something else").hexdigest(),  # tampered in transit
            "schema-version": "1",
            "module-type": "incubator",
        },
    )
    try:
        config = env.store.resolve_config(CLUSTER, "incubator1", version)
        report = env.deployer().execute(plan_config([incubator1], {"incubator1": config}))
        outcome = report.outcomes[0]
        assert outcome.status == "failed"
        assert outcome.reason == "config_checksum_mismatch"
        assert env.device("incubator1").deployed.config_version == "1.0.0"
    finally:
        env.clients.s3.delete_object(Bucket=env.settings.bucket, Key=key)


def test_unhealthy_config_is_rolled_back_on_the_device(env: Env) -> None:
    incubator1 = env.device("incubator1")
    version = "1.0.1-rc.998"
    key = config_key(CLUSTER, "incubator1", version)
    doc = {"module_name": "incubator1", "module_type": "incubator", "schema_version": 1}
    data = make_zip({"module.json": json.dumps(doc)})  # no hardware section
    env.clients.s3.put_object(
        Bucket=env.settings.bucket,
        Key=key,
        Body=data,
        Metadata={
            "sha256": hashlib.sha256(data).hexdigest(),
            "schema-version": "1",
            "module-type": "incubator",
        },
    )
    try:
        config = env.store.resolve_config(CLUSTER, "incubator1", version)
        report = env.deployer().execute(plan_config([incubator1], {"incubator1": config}))
        outcome = report.outcomes[0]
        assert outcome.status == "rolled_back"
        assert outcome.reason == "hardware_section_missing"
        assert outcome.state is not None
        assert outcome.state.config_version == "1.0.0"
    finally:
        env.clients.s3.delete_object(Bucket=env.settings.bucket, Key=key)


class FailOne:
    """Real SSM executor, except one device is 'unplugged'."""

    def __init__(self, inner: DeviceExecutor, instance_id: str) -> None:
        self.inner = inner
        self.instance_id = instance_id

    def run_many(
        self, scripts: Mapping[str, str], *, timeout_s: int, comment: str = ""
    ) -> dict[str, CommandResult]:
        real = {k: v for k, v in scripts.items() if k != self.instance_id}
        results = self.inner.run_many(real, timeout_s=timeout_s, comment=comment) if real else {}
        if self.instance_id in scripts:
            results[self.instance_id] = CommandResult(self.instance_id, "TimedOut", -1)
        return results


def test_release_is_all_or_nothing(env: Env, tmp_path: Path) -> None:
    try:
        env.store.resolve_image("incubator", "1.1.0")
        env.store.resolve_image("arm", "1.1.0")
    except Exception:
        pytest.skip("1.1.0 images not published (make seed-updates)")
    manifest = tmp_path / "1.1.0.yaml"
    manifest.write_text(
        BASELINE.read_text()
        .replace("version: 1.0.0", "version: 1.1.0")
        .replace("image: 1.0.0", "image: 1.1.0")
    )
    unplugged = env.device("incubator2").instance_id
    executor = FailOne(SsmExecutor(env.clients.ssm, poll_interval_s=0.5), unplugged)
    report = env.deploy_release(manifest, executor)
    statuses = {o.device.name: o.status for o in report.outcomes}
    assert statuses == {"arm1": "rolled_back", "incubator1": "rolled_back", "incubator2": "failed"}
    for device in env.devices():
        assert device.deployed.image_tag == "1.0.0", device.name
        assert device.deployed.release == "1.0.0", device.name
