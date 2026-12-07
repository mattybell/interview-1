"""Publish demo artifacts: module service images to ECR and per-device config zips to S3.

Two waves, so the demo can show "new artifacts available":

* ``initial``: every module type at image 1.0.0 and every device at config 1.0.0
  (schema 1). ``make seed`` deploys this as release 1.0.0.
* ``updates``: newer artifacts. Images arm 1.1.0 and 2.0.0 (2.0.0 needs config schema 2),
  fluid 1.1.0 and incubator 1.1.0. Configs 1.1.0 and arm 2.0.0 (schema 2). incubator2's 1.1.0
  config is **deliberately broken** (no hardware section) to demo on-device rollback.

The script is idempotent. Existing image tags are skipped (they are immutable anyway), and
config zips are byte-for-byte deterministic, so re-uploading is detected and skipped too.

Usage::

    python scripts/seed.py --wave initial|updates|all
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import ClientError

from fleetctl.artifacts import config_key, repository_name
from fleetctl.aws import AwsClients
from fleetctl.inventory import list_devices
from fleetctl.models import Device
from fleetctl.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
SERVICE_DIR = ROOT / "module_services"
FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)  # deterministic zips => stable sha256

# Hardware each module type drives (from the challenge diagram).
HARDWARE = {
    "arm": ["robotic_arm", "robotic_rail"],
    "fluid": ["fluid_handler"],
    "incubator": ["thermofisher_incubator"],
    "centrifuge": ["thermofisher_centrifuge", "motor_a", "motor_b"],
}


@dataclass(frozen=True)
class ImageRelease:
    """An image version to build."""

    module_type: str
    version: str
    config_schema: int


@dataclass(frozen=True)
class ConfigRelease:
    """A config version to generate for every device matching ``module_type``."""

    module_type: str
    version: str
    schema: int
    broken_for: frozenset[str] = frozenset()


WAVES: dict[str, tuple[list[ImageRelease], list[ConfigRelease]]] = {
    "initial": (
        [ImageRelease(t, "1.0.0", 1) for t in HARDWARE],
        [ConfigRelease(t, "1.0.0", 1) for t in HARDWARE],
    ),
    "updates": (
        [
            ImageRelease("arm", "1.1.0", 1),
            ImageRelease("arm", "2.0.0", 2),
            ImageRelease("fluid", "1.1.0", 1),
            ImageRelease("incubator", "1.1.0", 1),
        ],
        [
            ConfigRelease("arm", "1.1.0", 1),
            ConfigRelease("arm", "2.0.0", 2),
            ConfigRelease("fluid", "1.1.0", 1),
            ConfigRelease("incubator", "1.1.0", 1, broken_for=frozenset({"incubator2"})),
        ],
    ),
}


def log(message: str) -> None:
    """Print a progress line."""
    print(f"[seed] {message}", flush=True)


# ------------------------------------------------------------------------------------ images
def docker(*args: str, stdin: str | None = None) -> str:
    """Run a docker CLI command (argument list, never a shell string)."""
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        sys.exit("docker not found on PATH")
    result = subprocess.run(
        [docker_bin, *args], input=stdin, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        sys.exit(f"docker {args[0]} failed:\n{result.stderr.strip()}")
    return result.stdout


def publish_images(clients: AwsClients, releases: list[ImageRelease]) -> None:
    """Build and push each image unless its tag already exists."""
    auth = clients.ecr.get_authorization_token()["authorizationData"][0]
    user, password = base64.b64decode(auth["authorizationToken"]).decode().split(":", 1)
    registry = auth["proxyEndpoint"].removeprefix("https://").removeprefix("http://")
    docker("login", "--username", user, "--password-stdin", registry, stdin=password)

    for rel in releases:
        repo = repository_name(rel.module_type)
        if tag_exists(clients, repo, rel.version):
            log(f"image {repo}:{rel.version} exists, skipping (tags are immutable)")
            continue
        uri = clients.ecr.describe_repositories(repositoryNames=[repo])["repositories"][0][
            "repositoryUri"
        ]
        ref = f"{uri}:{rel.version}"
        log(f"building {ref} (config schema {rel.config_schema})")
        docker(
            "build",
            "--quiet",
            "--build-arg",
            f"MODULE_TYPE={rel.module_type}",
            "--build-arg",
            f"VERSION={rel.version}",
            "--build-arg",
            f"CONFIG_SCHEMA={rel.config_schema}",
            "--tag",
            ref,
            str(SERVICE_DIR),
        )
        docker("push", "--quiet", ref)
        log(f"pushed {ref}")


def tag_exists(clients: AwsClients, repo: str, tag: str) -> bool:
    """True if ``repo:tag`` is already in ECR."""
    try:
        clients.ecr.describe_images(repositoryName=repo, imageIds=[{"imageTag": tag}])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ImageNotFoundException":
            return False
        raise
    return True


# ------------------------------------------------------------------------------------ configs
def module_json(device: Device, rel: ConfigRelease, cluster_index: int) -> dict[str, object]:
    """The config document for one device. IPs are deterministic per cluster/device."""
    type_index = list(HARDWARE).index(device.module_type) + 1
    number = int("".join(ch for ch in device.name if ch.isdigit()) or "1")
    endpoints = {
        component: {"host": f"10.{cluster_index}.{type_index}.{number * 10 + k}", "port": 30000 + k}
        for k, component in enumerate(HARDWARE[device.module_type], start=1)
    }
    if rel.schema >= 2:  # noqa: PLR2004 - schema 2 adds protocol + timeouts per endpoint
        endpoints = {
            name: {**ep, "protocol": "tcp", "timeout_ms": 1500} for name, ep in endpoints.items()
        }
    doc: dict[str, object] = {
        "module_name": device.name,
        "module_type": device.module_type,
        "cluster": device.cluster,
        "schema_version": rel.schema,
        "config_version": rel.version,
        "hardware": endpoints,
        "settings": {"log_level": "info", "heartbeat_s": 5 if rel.version == "1.0.0" else 2},
    }
    if device.name in rel.broken_for:
        del doc["hardware"]  # the deliberate mistake the device health check will catch
    return doc


def build_zip(doc: dict[str, object]) -> bytes:
    """Deterministic zip containing ``module.json`` and a README."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in (
            ("module.json", json.dumps(doc, indent=2) + "\n"),
            ("README.txt", f"Config {doc['config_version']} for {doc['module_name']}\n"),
        ):
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def publish_configs(
    clients: AwsClients, settings: Settings, releases: list[ConfigRelease], devices: list[Device]
) -> None:
    """Upload each device's config zip with integrity metadata, skipping identical objects."""
    clusters = sorted({d.cluster for d in devices})
    for rel in releases:
        for device in (d for d in devices if d.module_type == rel.module_type):
            data = build_zip(module_json(device, rel, clusters.index(device.cluster) + 1))
            digest = hashlib.sha256(data).hexdigest()
            key = config_key(device.cluster, device.name, rel.version)
            existing = existing_sha(clients, settings.bucket, key)
            if existing == digest:
                continue
            if existing is not None:
                sys.exit(f"{key} already exists with different content; versions are immutable")
            clients.s3.put_object(
                Bucket=settings.bucket,
                Key=key,
                Body=data,
                ContentType="application/zip",
                Metadata={
                    "sha256": digest,
                    "schema-version": str(rel.schema),
                    "module-type": device.module_type,
                },
            )
            note = " (deliberately broken)" if device.name in rel.broken_for else ""
            log(f"config s3://{settings.bucket}/{key}{note}")


def existing_sha(clients: AwsClients, bucket: str, key: str) -> str | None:
    """sha256 metadata of an existing object, or None if it doesn't exist."""
    try:
        return clients.s3.head_object(Bucket=bucket, Key=key)["Metadata"].get("sha256")
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def main() -> None:
    """Entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--wave", choices=[*WAVES, "all"], default="initial")
    args = parser.parse_args()

    settings = Settings.from_env()
    clients = AwsClients.from_settings(settings)
    devices = list_devices(clients.ec2)
    if not devices:
        sys.exit("No devices found. Run `make infra-up` first.")
    log(f"{len(devices)} devices in {len({d.cluster for d in devices})} clusters")

    for wave in WAVES if args.wave == "all" else [args.wave]:
        images, configs = WAVES[wave]
        log(f"--- wave {wave}")
        publish_images(clients, images)
        publish_configs(clients, settings, configs, devices)
    log("done")


if __name__ == "__main__":
    main()
