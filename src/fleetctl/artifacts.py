"""Artifact discovery and resolution: module service images in ECR, config zips in S3.

Naming conventions (the contract with ``scripts/seed.py`` and the Terraform):

* Images: ECR repository ``module-<type>``, immutable semver tags, OCI labels
  ``com.multiplylabs.module-type`` and ``com.multiplylabs.config-schema``.
* Configs: ``s3://<bucket>/configs/<cluster>/<module_name>/<version>.zip`` with object metadata
  ``sha256``, ``schema-version`` and ``module-type``.
"""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError

from fleetctl import versions
from fleetctl.errors import ArtifactNotFoundError, InvalidArtifactError
from fleetctl.models import (
    LABEL_CONFIG_SCHEMA,
    LABEL_MODULE_TYPE,
    ConfigArtifact,
    Device,
    ImageArtifact,
    ImageSpec,
    Update,
)

if TYPE_CHECKING:
    from mypy_boto3_ecr import ECRClient
    from mypy_boto3_s3 import S3Client

REPO_PREFIX = "module-"
CONFIG_PREFIX = "configs"

_MANIFEST_TYPES = [
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
]
_INDEX_TYPES = {_MANIFEST_TYPES[0], _MANIFEST_TYPES[2]}

#: Callable that downloads a URL and returns the body (injectable for tests).
Fetcher = Callable[[str], bytes]


def repository_name(module_type: str) -> str:
    """ECR repository name for a module type (``arm`` → ``module-arm``)."""
    return f"{REPO_PREFIX}{module_type}"


def config_key(cluster: str, module_name: str, version: str) -> str:
    """S3 key of a device's config zip at a given version."""
    return f"{CONFIG_PREFIX}/{cluster}/{module_name}/{version}.zip"


def http_get(url: str, timeout: float = 10.0) -> bytes:
    """Download ``url``. Only http(s) is allowed (no ``file://`` or other schemes).

    Raises:
        InvalidArtifactError: For any other URL scheme.
    """
    if not url.startswith(("http://", "https://")):
        raise InvalidArtifactError(f"Refusing to fetch non-HTTP URL {url!r}")
    # Scheme validated above, so file:// and custom schemes are impossible here.
    with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310  # nosec B310
        body: bytes = response.read()
    return body


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


@dataclass
class ArtifactStore:
    """Read-only view of every published artifact.

    Args:
        ecr: ECR client.
        s3: S3 client (operator endpoint).
        s3_device: S3 client using the endpoint devices see (for presigned URLs).
        bucket: Config bucket name.
        fetch: Function used to download image config blobs (overridden in tests).
    """

    ecr: ECRClient
    s3: S3Client
    s3_device: S3Client
    bucket: str
    fetch: Fetcher = field(default=http_get)

    # ------------------------------------------------------------------ images
    def list_images(self, module_types: Iterable[str] | None = None) -> list[ImageArtifact]:
        """List every semver-tagged image in the ``module-*`` repositories.

        Args:
            module_types: Restrict to these module types. None means all.

        Returns:
            One entry per tag, sorted by module type then semver.
        """
        wanted = set(module_types) if module_types else None
        repos: list[str] = []
        for page in self.ecr.get_paginator("describe_repositories").paginate():
            for repo in page["repositories"]:
                name = repo["repositoryName"]
                if name.startswith(REPO_PREFIX) and (
                    wanted is None or name.removeprefix(REPO_PREFIX) in wanted
                ):
                    repos.append(name)

        images: list[ImageArtifact] = []
        for repo_name in repos:
            pages = self.ecr.get_paginator("describe_images").paginate(repositoryName=repo_name)
            for image_page in pages:
                for detail in image_page["imageDetails"]:
                    for tag in detail.get("imageTags", []):
                        if versions.parse(tag) is None:
                            continue
                        images.append(
                            ImageArtifact(
                                module_type=repo_name.removeprefix(REPO_PREFIX),
                                repository=repo_name,
                                tag=tag,
                                digest=detail["imageDigest"],
                                pushed_at=detail.get("imagePushedAt"),
                            )
                        )
        return sorted(images, key=lambda i: (i.module_type, versions.sort_key(i.tag)))

    def resolve_image(self, module_type: str, tag: str) -> ImageSpec:
        """Pin ``module_type:tag`` to a digest and read its labels.

        Args:
            module_type: e.g. ``arm``.
            tag: Semver tag, e.g. ``1.2.0``.

        Returns:
            A deployable :class:`ImageSpec`.

        Raises:
            ArtifactNotFoundError: Repository or tag doesn't exist.
            InvalidArtifactError: The image lacks the required labels, or they don't match.
        """
        repo = repository_name(module_type)
        try:
            detail = self.ecr.describe_images(repositoryName=repo, imageIds=[{"imageTag": tag}])[
                "imageDetails"
            ][0]
            uri = self.ecr.describe_repositories(repositoryNames=[repo])["repositories"][0][
                "repositoryUri"
            ]
        except ClientError as exc:
            if _error_code(exc) in {"ImageNotFoundException", "RepositoryNotFoundException"}:
                raise ArtifactNotFoundError(f"Image {repo}:{tag} not found in ECR") from exc
            raise
        digest = detail["imageDigest"]
        labels = self.read_image_labels(repo, digest)
        if labels.get(LABEL_MODULE_TYPE) != module_type:
            raise InvalidArtifactError(
                f"{repo}:{tag} has label {LABEL_MODULE_TYPE}={labels.get(LABEL_MODULE_TYPE)!r}, "
                f"expected {module_type!r}"
            )
        try:
            schema = int(labels[LABEL_CONFIG_SCHEMA])
        except (KeyError, ValueError) as exc:
            raise InvalidArtifactError(
                f"{repo}:{tag} is missing a valid {LABEL_CONFIG_SCHEMA} label"
            ) from exc
        return ImageSpec(
            module_type=module_type,
            repository=repo,
            repository_uri=uri,
            tag=tag,
            digest=digest,
            config_schema=schema,
        )

    def read_image_labels(self, repository: str, digest: str) -> dict[str, str]:
        """Read an image's OCI labels using only the ECR API.

        Walks index → linux platform manifest → config blob, the same way ``docker inspect``
        does, using ``BatchGetImage`` and ``GetDownloadUrlForLayer``.

        Args:
            repository: ECR repository name.
            digest: Image (or index) digest.

        Returns:
            The image's labels (empty dict if it has none).

        Raises:
            InvalidArtifactError: If the manifest can't be walked.
        """
        manifest = self._get_manifest(repository, digest)
        if manifest.get("mediaType") in _INDEX_TYPES or "manifests" in manifest:
            platform_digest = next(
                (
                    m["digest"]
                    for m in manifest.get("manifests", [])
                    if m.get("platform", {}).get("os") == "linux"
                    and m.get("platform", {}).get("architecture") != "unknown"
                ),
                None,
            )
            if platform_digest is None:
                raise InvalidArtifactError(f"{repository}@{digest}: no linux image in index")
            manifest = self._get_manifest(repository, platform_digest)
        try:
            config_digest = manifest["config"]["digest"]
        except KeyError as exc:
            raise InvalidArtifactError(f"{repository}@{digest}: manifest has no config") from exc
        url = self.ecr.get_download_url_for_layer(
            repositoryName=repository, layerDigest=config_digest
        )["downloadUrl"]
        config = json.loads(self.fetch(url))
        labels: dict[str, str] = (config.get("config") or {}).get("Labels") or {}
        return labels

    def _get_manifest(self, repository: str, digest: str) -> dict[str, Any]:
        response = self.ecr.batch_get_image(
            repositoryName=repository,
            imageIds=[{"imageDigest": digest}],
            acceptedMediaTypes=_MANIFEST_TYPES,
        )
        if not response.get("images"):
            raise InvalidArtifactError(f"{repository}@{digest}: manifest not found")
        manifest: dict[str, Any] = json.loads(response["images"][0]["imageManifest"])
        return manifest

    # ------------------------------------------------------------------ configs
    def list_configs(self, cluster: str, module_name: str | None = None) -> list[ConfigArtifact]:
        """List config zips for a cluster (optionally one device) without HEAD requests.

        Returns:
            Configs sorted by device then semver. Metadata fields are None.
        """
        prefix = f"{CONFIG_PREFIX}/{cluster}/" + (f"{module_name}/" if module_name else "")
        found: list[ConfigArtifact] = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        ):
            for obj in page.get("Contents", []):
                parts = obj["Key"].split("/")
                if len(parts) != 4 or not parts[3].endswith(".zip"):  # noqa: PLR2004
                    continue
                version = parts[3].removesuffix(".zip")
                if versions.parse(version) is None:
                    continue
                found.append(
                    ConfigArtifact(
                        cluster=cluster,
                        module_name=parts[2],
                        version=version,
                        key=obj["Key"],
                        size=obj.get("Size"),
                        last_modified=obj.get("LastModified"),
                    )
                )
        return sorted(found, key=lambda c: (c.module_name, versions.sort_key(c.version)))

    def resolve_config(self, cluster: str, module_name: str, version: str) -> ConfigArtifact:
        """Look up one config zip and its integrity metadata.

        Raises:
            ArtifactNotFoundError: No such object.
            InvalidArtifactError: The object has no ``sha256`` / ``schema-version`` metadata.
        """
        key = config_key(cluster, module_name, version)
        try:
            head = self.s3.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
                raise ArtifactNotFoundError(
                    f"Config {module_name}@{version} not found (s3://{self.bucket}/{key})"
                ) from exc
            raise
        meta = head.get("Metadata", {})
        sha256, schema = meta.get("sha256"), meta.get("schema-version")
        if not sha256 or not schema or not schema.isdigit():
            raise InvalidArtifactError(
                f"Config {module_name}@{version} is missing sha256/schema-version metadata"
            )
        return ConfigArtifact(
            cluster=cluster,
            module_name=module_name,
            version=version,
            key=key,
            size=head.get("ContentLength"),
            last_modified=head.get("LastModified"),
            sha256=sha256,
            schema_version=int(schema),
            module_type=meta.get("module-type"),
        )

    def download_config(self, config: ConfigArtifact) -> bytes:
        """Download a config zip (operator side, for inspection during validation)."""
        body: bytes = self.s3.get_object(Bucket=self.bucket, Key=config.key)["Body"].read()
        return body

    def presign_config(self, config: ConfigArtifact, expires_s: int = 900) -> str:
        """Short-lived GET URL a device can use without any AWS credentials."""
        return self.s3_device.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": config.key},
            ExpiresIn=expires_s,
        )

    # ------------------------------------------------------------------ updates
    def find_updates(
        self, devices: Iterable[Device], *, include_prerelease: bool = False
    ) -> list[Update]:
        """Compare what each device runs with the newest published artifacts.

        Args:
            devices: Devices to check (typically one cluster).
            include_prerelease: Offer ``-rc`` style versions as updates.

        Returns:
            One :class:`Update` per (device, artifact kind) that has something newer.
        """
        devices = list(devices)
        images_by_type: dict[str, list[str]] = {}
        for image in self.list_images({d.module_type for d in devices}):
            images_by_type.setdefault(image.module_type, []).append(image.tag)

        updates: list[Update] = []
        for cluster in sorted({d.cluster for d in devices}):
            configs_by_device: dict[str, list[str]] = {}
            for cfg in self.list_configs(cluster):
                configs_by_device.setdefault(cfg.module_name, []).append(cfg.version)
            for device in (d for d in devices if d.cluster == cluster):
                newest_image = versions.latest(
                    images_by_type.get(device.module_type, []),
                    include_prerelease=include_prerelease,
                )
                if newest_image and versions.is_newer(newest_image, device.deployed.image_tag):
                    updates.append(
                        Update(
                            device.name,
                            device.module_type,
                            "image",
                            device.deployed.image_tag,
                            newest_image,
                        )
                    )
                newest_cfg = versions.latest(
                    configs_by_device.get(device.name, []), include_prerelease=include_prerelease
                )
                if newest_cfg and versions.is_newer(newest_cfg, device.deployed.config_version):
                    updates.append(
                        Update(
                            device.name,
                            device.module_type,
                            "config",
                            device.deployed.config_version,
                            newest_cfg,
                        )
                    )
        return updates
