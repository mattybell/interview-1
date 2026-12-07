"""Artifact discovery and resolution against moto."""

from __future__ import annotations

from dataclasses import replace

import pytest

from fleetctl.artifacts import http_get
from fleetctl.errors import ArtifactNotFoundError, InvalidArtifactError
from fleetctl.inventory import list_devices
from fleetctl.models import LABEL_CONFIG_SCHEMA, LABEL_MODULE_TYPE, DeployedState
from tests.conftest import Fleet


def test_list_images_only_semver_tags_in_module_repos(fleet: Fleet) -> None:
    fleet.push_image("arm", "1.10.0")
    fleet.push_image("arm", "1.2.0")
    fleet.clients.ecr.create_repository(repositoryName="unrelated")
    images = fleet.store.list_images()
    assert [(i.module_type, i.tag) for i in images] == [
        ("arm", "1.0.0"),
        ("arm", "1.2.0"),
        ("arm", "1.10.0"),
        ("incubator", "1.0.0"),
    ]
    assert [i.tag for i in fleet.store.list_images(["incubator"])] == ["1.0.0"]


def test_resolve_image_pins_digest_and_reads_labels(fleet: Fleet) -> None:
    digest = fleet.push_image("arm", "2.0.0", schema=2)
    spec = fleet.store.resolve_image("arm", "2.0.0")
    assert spec.digest == digest
    assert spec.config_schema == 2
    assert spec.repository == "module-arm"
    assert spec.repository_uri.endswith("/module-arm")


def test_resolve_image_walks_an_oci_index(fleet: Fleet) -> None:
    fleet.push_image("arm", "3.0.0", schema=3, as_index=True)
    assert fleet.store.resolve_image("arm", "3.0.0").config_schema == 3


@pytest.mark.parametrize(("module_type", "tag"), [("arm", "9.9.9"), ("nope", "1.0.0")])
def test_resolve_image_not_found(fleet: Fleet, module_type: str, tag: str) -> None:
    with pytest.raises(ArtifactNotFoundError):
        fleet.store.resolve_image(module_type, tag)


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ({LABEL_MODULE_TYPE: "incubator", LABEL_CONFIG_SCHEMA: "1"}, "expected 'arm'"),
        ({LABEL_MODULE_TYPE: "arm"}, "config-schema"),
        ({LABEL_MODULE_TYPE: "arm", LABEL_CONFIG_SCHEMA: "one"}, "config-schema"),
    ],
)
def test_resolve_image_rejects_bad_labels(
    fleet: Fleet, labels: dict[str, str], message: str
) -> None:
    fleet.push_image("arm", "4.0.0", labels=labels)
    with pytest.raises(InvalidArtifactError, match=message):
        fleet.store.resolve_image("arm", "4.0.0")


def test_read_labels_rejects_index_without_linux_image(fleet: Fleet) -> None:
    ecr = fleet.clients.ecr
    original = ecr.batch_get_image
    ecr.batch_get_image = lambda **kw: {  # type: ignore[method-assign]
        "images": [{"imageManifest": '{"manifests": [{"digest": "d", "platform": {"os": "x"}}]}'}]
    }
    with pytest.raises(InvalidArtifactError, match="no linux image"):
        fleet.store.read_image_labels("module-arm", "sha256:x")
    ecr.batch_get_image = lambda **kw: {"images": [{"imageManifest": "{}"}]}  # type: ignore[method-assign]
    with pytest.raises(InvalidArtifactError, match="no config"):
        fleet.store.read_image_labels("module-arm", "sha256:x")
    ecr.batch_get_image = lambda **kw: {"images": []}  # type: ignore[method-assign]
    with pytest.raises(InvalidArtifactError, match="manifest not found"):
        fleet.store.read_image_labels("module-arm", "sha256:x")
    ecr.batch_get_image = original  # type: ignore[method-assign]


def test_list_and_resolve_configs(fleet: Fleet) -> None:
    sha = fleet.put_config("cluster-a", "arm1", "1.1.0", module_type="arm")
    fleet.clients.s3.put_object(Bucket="fleet-artifacts", Key="configs/cluster-a/arm1/notes.txt")
    fleet.clients.s3.put_object(Bucket="fleet-artifacts", Key="configs/cluster-a/arm1/x.zip")
    listed = fleet.store.list_configs("cluster-a", "arm1")
    assert [c.version for c in listed] == ["1.0.0", "1.1.0"]
    assert len(fleet.store.list_configs("cluster-a")) == 4

    config = fleet.store.resolve_config("cluster-a", "arm1", "1.1.0")
    assert (config.sha256, config.schema_version, config.module_type) == (sha, 1, "arm")
    assert fleet.store.download_config(config)[:2] == b"PK"
    url = fleet.store.presign_config(config)
    assert "configs/cluster-a/arm1/1.1.0.zip" in url


def test_resolve_config_errors(fleet: Fleet) -> None:
    with pytest.raises(ArtifactNotFoundError, match=r"arm1@9\.0\.0"):
        fleet.store.resolve_config("cluster-a", "arm1", "9.0.0")
    fleet.put_config("cluster-a", "arm1", "2.0.0", module_type="arm", metadata={"sha256": "x"})
    with pytest.raises(InvalidArtifactError, match="metadata"):
        fleet.store.resolve_config("cluster-a", "arm1", "2.0.0")


def test_find_updates_compares_deployed_with_latest(fleet: Fleet) -> None:
    fleet.push_image("arm", "1.1.0")
    fleet.push_image("arm", "2.0.0-rc.1")
    fleet.put_config("cluster-a", "arm2", "1.0.1", module_type="arm")
    devices = list_devices(fleet.clients.ec2, "cluster-a")
    current = DeployedState(image_tag="1.0.0", config_version="1.0.0")
    devices = [replace(d, deployed=current) for d in devices]

    updates = {(u.device, u.kind): u.latest for u in fleet.store.find_updates(devices)}
    assert updates == {
        ("arm1", "image"): "1.1.0",
        ("arm2", "image"): "1.1.0",
        ("arm2", "config"): "1.0.1",
    }

    with_rc = fleet.store.find_updates(devices, include_prerelease=True)
    assert {u.latest for u in with_rc if u.kind == "image"} == {"2.0.0-rc.1"}


def test_find_updates_for_never_deployed_devices(fleet: Fleet) -> None:
    devices = list_devices(fleet.clients.ec2, "cluster-a")
    kinds = {(u.device, u.kind, u.current) for u in fleet.store.find_updates(devices)}
    assert ("incubator1", "config", None) in kinds
    assert len(kinds) == 6


def test_http_get_refuses_non_http_schemes() -> None:
    with pytest.raises(InvalidArtifactError):
        http_get("file:///etc/passwd")
