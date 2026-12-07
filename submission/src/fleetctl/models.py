"""Plain data types shared across fleetctl.

These are deliberately simple frozen dataclasses: no AWS calls and no behaviour beyond small derived
properties. Pydantic is used only where untrusted input is parsed (release manifests, see
:mod:`fleetctl.releases`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

#: EC2 tag keys that identify a device. Set by Terraform.
TAG_CLUSTER = "Cluster"
TAG_MODULE_TYPE = "ModuleType"
TAG_MODULE_NAME = "ModuleName"

#: EC2 tag keys fleetctl writes after every successful deploy (a fast cache of device state).
TAG_PREFIX = "fleetctl:"
STATE_TAGS = {
    "image_repo": "fleetctl:image-repo",
    "image_tag": "fleetctl:image-tag",
    "image_digest": "fleetctl:image-digest",
    "image_schema": "fleetctl:image-config-schema",
    "config_version": "fleetctl:config-version",
    "config_sha256": "fleetctl:config-sha256",
    "config_schema": "fleetctl:config-schema",
    "release": "fleetctl:release",
    "deployed_at": "fleetctl:deployed-at",
    "deployment_id": "fleetctl:deployment-id",
}

#: OCI image labels that module service images must carry.
LABEL_MODULE_TYPE = "com.multiplylabs.module-type"
LABEL_CONFIG_SCHEMA = "com.multiplylabs.config-schema"

DeployKind = Literal["image", "config", "release", "rollback"]


@dataclass(frozen=True)
class DeployedState:
    """What is running on a device, as reported by the device or cached in its tags.

    All fields are optional because a freshly provisioned device has nothing deployed yet.
    """

    image_repo: str | None = None
    image_tag: str | None = None
    image_digest: str | None = None
    image_schema: int | None = None
    config_version: str | None = None
    config_sha256: str | None = None
    config_schema: int | None = None
    release: str | None = None
    deployed_at: str | None = None
    deployment_id: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when nothing has ever been deployed to the device."""
        return self.image_digest is None and self.config_version is None

    @classmethod
    def from_mapping(cls, data: dict[str, str]) -> DeployedState:
        """Build a state from string key/values (EC2 tags or a device's ``state.json``).

        Unknown keys are ignored; integer fields are parsed leniently (bad values become None).
        """

        def as_int(value: str | None) -> int | None:
            try:
                return int(value) if value not in (None, "") else None
            except ValueError:
                return None

        def as_str(key: str) -> str | None:
            return data.get(key) or None

        return cls(
            image_repo=as_str("image_repo"),
            image_tag=as_str("image_tag"),
            image_digest=as_str("image_digest"),
            image_schema=as_int(data.get("image_schema")),
            config_version=as_str("config_version"),
            config_sha256=as_str("config_sha256"),
            config_schema=as_int(data.get("config_schema")),
            release=as_str("release"),
            deployed_at=as_str("deployed_at"),
            deployment_id=as_str("deployment_id"),
        )

    def to_mapping(self) -> dict[str, str]:
        """Inverse of :meth:`from_mapping`. Fields that are None are omitted."""
        return {key: str(value) for key in STATE_TAGS if (value := getattr(self, key)) is not None}


@dataclass(frozen=True)
class Device:
    """One module server (an EC2 instance) in a cluster."""

    instance_id: str
    name: str
    module_type: str
    cluster: str
    ec2_state: str
    private_ip: str | None = None
    deployed: DeployedState = field(default_factory=DeployedState)


@dataclass(frozen=True)
class ImageArtifact:
    """A tagged module service image in ECR (as listed, labels not yet read)."""

    module_type: str
    repository: str
    tag: str
    digest: str
    pushed_at: datetime | None = None


@dataclass(frozen=True)
class ImageSpec:
    """A fully resolved, deployable image: tag pinned to a digest, labels read.

    Attributes:
        module_type: Module type the image is built for (from its label).
        repository: ECR repository name, e.g. ``module-arm``.
        repository_uri: Full URI, e.g. ``<acct>.dkr.ecr.<region>.amazonaws.com/module-arm``.
        tag: Immutable semver tag.
        digest: ``sha256:...`` digest the tag resolved to. This is what gets deployed.
        config_schema: Config schema version this image's service requires.
    """

    module_type: str
    repository: str
    repository_uri: str
    tag: str
    digest: str
    config_schema: int

    @property
    def registry_host(self) -> str:
        """Registry hostname (everything before the first ``/`` of the URI)."""
        return self.repository_uri.split("/", 1)[0]


@dataclass(frozen=True)
class ConfigArtifact:
    """A versioned config zip for one device, stored in S3.

    ``sha256``, ``schema_version`` and ``module_type`` come from S3 object metadata. They are
    None when listed cheaply without a HEAD request.
    """

    cluster: str
    module_name: str
    version: str
    key: str
    size: int | None = None
    last_modified: datetime | None = None
    sha256: str | None = None
    schema_version: int | None = None
    module_type: str | None = None


@dataclass(frozen=True)
class Update:
    """A newer artifact is available for a device."""

    device: str
    module_type: str
    kind: Literal["image", "config"]
    current: str | None
    latest: str
