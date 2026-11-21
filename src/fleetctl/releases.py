"""Releases: validated collections of artifacts deployed together as a unit (bonus requirement).

A release manifest pins, for every module type in a cluster, one image tag and one config
version per device::

    apiVersion: fleetctl/v1
    kind: Release
    cluster: cluster-a
    version: 1.1.0
    description: Arm motion tuning + incubator firmware bump
    modules:
      arm:
        image: 1.1.0
        digest: sha256:...        # optional extra pin; must match the tag if given
        configs: {arm1: 1.1.0, arm2: 1.1.0}

``validate`` resolves and checks everything without touching a device. ``deploy`` runs the
result as one all-or-nothing deployment.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from fleetctl import versions
from fleetctl.artifacts import ArtifactStore
from fleetctl.configzip import inspect_config_zip
from fleetctl.deploy import DeployPlan, PlanItem, compatibility_problems, new_deployment_id
from fleetctl.errors import FleetctlError, ManifestError
from fleetctl.models import ConfigArtifact, Device, ImageSpec

_NAME = r"^[a-z0-9][a-z0-9-]{0,62}$"


def _semver(value: str) -> str:
    if versions.parse(value) is None:
        raise ValueError(f"{value!r} is not a valid version")
    return value


class ModuleRelease(BaseModel):
    """Pinned artifacts for one module type."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    image: str
    digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    configs: dict[str, str] = Field(min_length=1)

    @field_validator("image")
    @classmethod
    def _image_is_semver(cls, value: str) -> str:
        return _semver(value)

    @field_validator("configs")
    @classmethod
    def _configs_are_semver(cls, value: dict[str, str]) -> dict[str, str]:
        for version in value.values():
            _semver(version)
        return value


class ReleaseManifest(BaseModel):
    """A release manifest file (see module docstring for the format)."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    api_version: Literal["fleetctl/v1"] = Field(alias="apiVersion")
    kind: Literal["Release"]
    cluster: str = Field(pattern=_NAME)
    version: str
    description: str = ""
    modules: dict[str, ModuleRelease] = Field(min_length=1)

    @field_validator("version")
    @classmethod
    def _version_is_semver(cls, value: str) -> str:
        return _semver(value)

    @model_validator(mode="after")
    def _devices_listed_once(self) -> ReleaseManifest:
        seen: dict[str, str] = {}
        for module_type, module in self.modules.items():
            for device in module.configs:
                if device in seen:
                    raise ValueError(
                        f"device {device!r} listed under both {seen[device]!r} and {module_type!r}"
                    )
                seen[device] = module_type
        return self

    def device_types(self) -> dict[str, str]:
        """Map every device in the manifest to its module type."""
        return {d: t for t, m in self.modules.items() for d in m.configs}


def load_manifest(path: str | Path) -> ReleaseManifest:
    """Read and schema-validate a release manifest.

    Raises:
        ManifestError: File unreadable, not YAML, or fails schema validation.
    """
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ManifestError(f"Cannot read manifest {path}: {exc}") from exc
    try:
        return ReleaseManifest.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors()
        )
        raise ManifestError(f"Invalid manifest {path}: {details}") from exc


@dataclass(frozen=True)
class Check:
    """One validation check and its result."""

    name: str
    ok: bool
    detail: str = ""


@dataclass
class ReleaseValidation:
    """Result of :func:`validate_release`."""

    manifest: ReleaseManifest
    checks: list[Check] = field(default_factory=list)
    items: list[PlanItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True if every check passed."""
        return all(c.ok for c in self.checks)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        """Record a check."""
        self.checks.append(Check(name, ok, detail))


def validate_release(
    manifest: ReleaseManifest,
    devices: Sequence[Device],
    store: ArtifactStore,
    *,
    inspect_contents: bool = True,
) -> ReleaseValidation:
    """Check that a release can be deployed safely, without touching any device.

    Args:
        manifest: Parsed manifest.
        devices: Every device currently in the manifest's cluster.
        store: Artifact store.
        inspect_contents: Also download each config zip and inspect it (sha256, zip-slip,
            ``module.json``). This is slower but catches bad content before deploy.

    Returns:
        A :class:`ReleaseValidation`. ``items`` is only complete when ``ok`` is True.
    """
    result = ReleaseValidation(manifest=manifest)
    by_name = {d.name: d for d in devices}
    wanted = manifest.device_types()

    # 1. coverage: the release must describe the whole cluster, and nothing else
    result.add("cluster has devices", bool(devices), manifest.cluster)
    missing = sorted(set(by_name) - set(wanted))
    unknown = sorted(set(wanted) - set(by_name))
    wrong_type = sorted(
        n for n, t in wanted.items() if n in by_name and by_name[n].module_type != t
    )
    result.add("every device covered", not missing, ", ".join(missing) or "all devices listed")
    result.add("no unknown devices", not unknown, ", ".join(unknown) or "ok")
    result.add("device types match", not wrong_type, ", ".join(wrong_type) or "ok")
    not_running = sorted(f"{d.name} ({d.ec2_state})" for d in devices if d.ec2_state != "running")
    result.add("devices running", not not_running, ", ".join(not_running) or "ok")

    # 2. images exist, carry correct labels and match any digest pin
    images: dict[str, ImageSpec] = {}
    for module_type, module in sorted(manifest.modules.items()):
        label = f"image {module_type}:{module.image}"
        try:
            image = store.resolve_image(module_type, module.image)
        except FleetctlError as exc:
            result.add(label, ok=False, detail=str(exc))
            continue
        if module.digest and module.digest != image.digest:
            result.add(
                label,
                ok=False,
                detail=f"tag points at {image.digest}, manifest pins {module.digest}",
            )
            continue
        images[module_type] = image
        result.add(
            label, ok=True, detail=f"{image.digest[:19]}… needs config schema {image.config_schema}"
        )

    # 3. configs exist, have integrity metadata, and (optionally) clean content
    configs: dict[str, ConfigArtifact] = {}
    for name, module_type in sorted(wanted.items()):
        version = manifest.modules[module_type].configs[name]
        label = f"config {name}@{version}"
        try:
            config = store.resolve_config(manifest.cluster, name, version)
        except FleetctlError as exc:
            result.add(label, ok=False, detail=str(exc))
            continue
        problems = []
        if inspect_contents:
            problems = inspect_config_zip(
                store.download_config(config),
                expected_sha256=config.sha256,
                module_name=name,
                module_type=module_type,
                schema_version=config.schema_version,
            )
        if problems:
            result.add(label, ok=False, detail="; ".join(problems))
            continue
        configs[name] = config
        result.add(label, ok=True, detail=f"schema {config.schema_version}, sha256 ok")

    # 4. compatibility: every device's image and config must agree on the schema
    for device in devices:
        target_image = images.get(wanted.get(device.name, ""))
        target_config = configs.get(device.name)
        if target_image is None or target_config is None:
            continue
        item = PlanItem(
            device=device, image=target_image, config=target_config, release=manifest.version
        )
        problems = compatibility_problems([item])
        result.add(f"compatible {device.name}", not problems, "; ".join(problems) or "ok")
        result.items.append(item)
    return result


def plan_release(validation: ReleaseValidation, *, deployment_id: str | None = None) -> DeployPlan:
    """Turn a successful validation into a deploy plan.

    Raises:
        ManifestError: If validation failed.
    """
    if not validation.ok:
        failed = [c.name for c in validation.checks if not c.ok]
        raise ManifestError(f"Release failed validation: {', '.join(failed)}")
    return DeployPlan(
        deployment_id=deployment_id or new_deployment_id(),
        cluster=validation.manifest.cluster,
        kind="release",
        items=tuple(validation.items),
    )
