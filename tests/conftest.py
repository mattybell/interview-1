"""Shared fixtures: a moto-backed fleet and a fake device executor.

Unit tests never touch the network. moto provides EC2/ECR/S3/SSM/DynamoDB, and
:class:`FakeDevices` stands in for real module servers by interpreting the *rendered* deploy
script header exactly like ``deploy.sh`` would.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shlex
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import boto3
import pytest
from moto import mock_aws

from fleetctl.artifacts import ArtifactStore, config_key, repository_name
from fleetctl.aws import AwsClients
from fleetctl.executor import CommandResult
from fleetctl.ledger import Ledger
from fleetctl.models import LABEL_CONFIG_SCHEMA, LABEL_MODULE_TYPE
from fleetctl.settings import Settings

REGION = "us-east-1"
BUCKET = "fleet-artifacts"
TABLE = "fleet-deployments"


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy credentials so nothing can ever reach a real account."""
    for key in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "FLEETCTL_ENDPOINT_URL", "FLEETCTL_CLUSTER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        endpoint_url="http://localhost:4566",
        device_endpoint_url="http://floci:4566",
        region=REGION,
        bucket=BUCKET,
        table=TABLE,
        cluster="cluster-a",
        command_timeout_s=5,
        health_timeout_s=1,
    )


# ------------------------------------------------------------------------------------ registry
class Registry:
    """Image config blobs (labels) keyed by config digest, served by a fake ``fetch``."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def fetch(self, url: str) -> bytes:
        return self.blobs[url.rsplit("/", 1)[1]]


@dataclass
class Fleet:
    """Handles to a fully provisioned moto fleet."""

    clients: AwsClients
    registry: Registry
    store: ArtifactStore
    ledger: Ledger
    instances: dict[str, str] = field(default_factory=dict)  # "cluster/name" -> instance id

    # -------------------------------------------------------------- builders
    def add_device(self, cluster: str, module_type: str, name: str) -> str:
        ec2 = self.clients.ec2
        instance_id = ec2.run_instances(
            ImageId="ami-12345678",
            MinCount=1,
            MaxCount=1,
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Cluster", "Value": cluster},
                        {"Key": "ModuleType", "Value": module_type},
                        {"Key": "ModuleName", "Value": name},
                    ],
                }
            ],
        )["Instances"][0]["InstanceId"]
        self.instances[f"{cluster}/{name}"] = instance_id
        return instance_id

    def push_image(
        self,
        module_type: str,
        tag: str,
        *,
        schema: int = 1,
        labels: dict[str, str] | None = None,
        as_index: bool = False,
    ) -> str:
        """Put an image whose config blob carries the given labels. Returns its digest."""
        ecr = self.clients.ecr
        repo = repository_name(module_type)
        with contextlib.suppress(ecr.exceptions.RepositoryAlreadyExistsException):
            ecr.create_repository(repositoryName=repo)
        config_labels = (
            labels
            if labels is not None
            else {LABEL_MODULE_TYPE: module_type, LABEL_CONFIG_SCHEMA: str(schema)}
        )
        blob = json.dumps({"config": {"Labels": config_labels}}).encode()
        config_digest = "sha256:" + hashlib.sha256(blob).hexdigest()
        self.registry.blobs[config_digest] = blob
        layer = "sha256:" + hashlib.sha256(f"{module_type}:{tag}".encode()).hexdigest()
        manifest = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
            "config": {"mediaType": "application/json", "digest": config_digest, "size": 1},
            "layers": [{"mediaType": "x", "digest": layer, "size": 1}],
        }
        put = ecr.put_image(
            repositoryName=repo,
            imageManifest=json.dumps(manifest),
            imageManifestMediaType=manifest["mediaType"],
            **({} if as_index else {"imageTag": tag}),
        )
        digest: str = put["image"]["imageId"]["imageDigest"]
        if as_index:
            index = {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {"digest": digest, "platform": {"os": "linux", "architecture": "amd64"}},
                    {"digest": "sha256:" + "0" * 64, "platform": {"os": "unknown"}},
                ],
                "layers": [{"digest": layer + "-index"}],  # moto derives digests from layers
            }
            put = ecr.put_image(
                repositoryName=repo,
                imageManifest=json.dumps(index),
                imageManifestMediaType=index["mediaType"],
                imageTag=tag,
            )
            digest = put["image"]["imageId"]["imageDigest"]
        return digest

    def put_config(
        self,
        cluster: str,
        name: str,
        version: str,
        *,
        module_type: str,
        schema: int = 1,
        doc: dict[str, Any] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """Upload a config zip with integrity metadata. Returns its sha256."""
        data = make_zip(
            {
                "module.json": json.dumps(
                    doc
                    if doc is not None
                    else {
                        "module_name": name,
                        "module_type": module_type,
                        "schema_version": schema,
                        "hardware": {"robot": {"host": "10.0.0.1", "port": 1}},
                    }
                )
            }
        )
        sha = hashlib.sha256(data).hexdigest()
        meta = (
            metadata
            if metadata is not None
            else {"sha256": sha, "schema-version": str(schema), "module-type": module_type}
        )
        self.clients.s3.put_object(
            Bucket=BUCKET, Key=config_key(cluster, name, version), Body=data, Metadata=meta
        )
        return sha


def make_zip(files: Mapping[str, str | bytes], *, symlinks: tuple[str, ...] = ()) -> bytes:
    """Build a zip in memory (``symlinks`` entries get a symlink mode)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            if name in symlinks:
                info.external_attr = 0o120777 << 16
            archive.writestr(info, content)
    return buffer.getvalue()


@pytest.fixture
def fleet(settings: Settings) -> Iterator[Fleet]:
    """cluster-a: arm1, arm2, incubator1 with image/config 1.0.0 published (not deployed)."""
    with mock_aws():
        session = boto3.session.Session(region_name=REGION)
        clients = AwsClients(
            ec2=session.client("ec2"),
            ecr=session.client("ecr"),
            s3=session.client("s3"),
            s3_device=session.client("s3"),
            ssm=session.client("ssm"),
            dynamodb=session.client("dynamodb"),
        )
        clients.s3.create_bucket(Bucket=BUCKET)
        clients.dynamodb.create_table(
            TableName=TABLE,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
        )
        # moto doesn't implement GetDownloadUrlForLayer; serve blobs from the fake registry.
        clients.ecr.get_download_url_for_layer = lambda **kw: {  # type: ignore[method-assign]
            "downloadUrl": f"http://registry.test/v2/blobs/{kw['layerDigest']}",
            "layerDigest": kw["layerDigest"],
        }
        registry = Registry()
        store = ArtifactStore(clients.ecr, clients.s3, clients.s3_device, BUCKET, registry.fetch)
        fleet = Fleet(clients, registry, store, Ledger(clients.dynamodb, TABLE))

        for module_type, name in (("arm", "arm1"), ("arm", "arm2"), ("incubator", "incubator1")):
            fleet.add_device("cluster-a", module_type, name)
            fleet.put_config("cluster-a", name, "1.0.0", module_type=module_type)
        fleet.push_image("arm", "1.0.0")
        fleet.push_image("incubator", "1.0.0")
        yield fleet


# ------------------------------------------------------------------------------------ devices
class FakeDevices:
    """A :class:`~fleetctl.executor.DeviceExecutor` that simulates module servers.

    It parses the variables fleetctl injected into the deploy script and applies the same
    "keep current unless given" rules as ``deploy.sh``. Failure modes can be set per instance:

    * ``"unhealthy"``: new version fails its health check; device rolls back (exit 3)
    * ``"fail"``: fails before switching (exit 2), e.g. checksum mismatch
    * ``"timeout"``: never answers
    * ``"garbage"``: prints no result line
    """

    def __init__(self) -> None:
        self.state: dict[str, dict[str, str]] = {}
        self.failures: dict[str, str] = {}
        self.scripts: dict[str, list[str]] = {}

    def run_many(
        self, scripts: Mapping[str, str], *, timeout_s: int, comment: str = ""
    ) -> dict[str, CommandResult]:
        return {iid: self._run(iid, script) for iid, script in scripts.items()}

    def _run(self, iid: str, script: str) -> CommandResult:
        self.scripts.setdefault(iid, []).append(script)
        mode = self.failures.get(iid)
        if mode == "timeout":
            return CommandResult(iid, "TimedOut", -1, stderr="fleetctl gave up waiting")
        if mode == "garbage":
            return CommandResult(iid, "Failed", 1, stdout="segfault", stderr="boom\n")
        current = self.state.get(iid, {})
        if "FLEETCTL_STATE_BEGIN" in script and "DEPLOYMENT_ID=" not in script:  # probe
            body = json.dumps(current or {})
            return CommandResult(
                iid,
                "Success",
                0,
                stdout=f"FLEETCTL_STATE_BEGIN\n{body}\nFLEETCTL_STATE_END\n"
                f"FLEETCTL_SERVICE running\nFLEETCTL_HEALTH ok\n",
            )
        env = parse_header(script)
        if mode == "fail":
            return self._result(iid, current, "failed", "config_checksum_mismatch", 2)
        if mode == "unhealthy":
            return self._result(iid, current, "rolled_back", "hardware_section_missing", 3)
        new = dict(current)
        if env["IMAGE_DIGEST"]:
            new.update(
                image_repo=env["IMAGE_REPO"],
                image_tag=env["IMAGE_TAG"],
                image_digest=env["IMAGE_DIGEST"],
                image_schema=env["IMAGE_SCHEMA"],
            )
        if env["CONFIG_VERSION"]:
            new.update(
                config_version=env["CONFIG_VERSION"],
                config_sha256=env["CONFIG_SHA256"],
                config_schema=env["CONFIG_SCHEMA"],
            )
        new.update(
            release=env["RELEASE"], deployment_id=env["DEPLOYMENT_ID"], deployed_at="2026-11-21"
        )
        self.state[iid] = new
        return self._result(iid, new, "success", "ok", 0)

    @staticmethod
    def _result(
        iid: str, state: dict[str, str], status: str, reason: str, code: int
    ) -> CommandResult:
        stdout = (
            f"FLEETCTL_STATE_BEGIN\n{json.dumps(state or {})}\nFLEETCTL_STATE_END\n"
            f'FLEETCTL_RESULT {{"status": "{status}", "reason": "{reason}"}}\n'
        )
        return CommandResult(iid, "Success" if code == 0 else "Failed", code, stdout=stdout)


def parse_header(script: str) -> dict[str, str]:
    """Extract the ``NAME='value'`` lines fleetctl injects at the top of a deploy script."""
    env: dict[str, str] = {}
    for line in script.splitlines():
        if line.startswith("# --- injected"):
            continue
        if line.startswith("#!"):
            continue
        if "=" not in line or not line.split("=", 1)[0].isupper():
            break
        name, raw = line.split("=", 1)
        env[name] = shlex.split(raw)[0] if raw else ""
    return env


@pytest.fixture
def devices() -> FakeDevices:
    return FakeDevices()
