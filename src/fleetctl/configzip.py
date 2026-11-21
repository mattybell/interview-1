"""Static inspection of config zips, done without extracting anything.

Used by ``fleetctl release validate`` so that a bad config is caught on the operator's machine
*before* it ever reaches a device. The device repeats the critical checks (size, sha256,
symlinks) because it must not trust the network either.

Checks:

* sha256 of the zip matches the ``sha256`` metadata recorded at publish time
* no absolute paths, ``..`` components, backslashes or symlinks (zip-slip)
* total uncompressed size and per-entry compression ratio are bounded (zip bombs)
* ``module.json`` exists, is valid JSON, and names the right device, type and schema
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from pathlib import PurePosixPath

from fleetctl.device_script import MAX_CONFIG_BYTES

MAX_RATIO = 100


def inspect_config_zip(
    data: bytes,
    *,
    expected_sha256: str | None,
    module_name: str,
    module_type: str,
    schema_version: int | None,
) -> list[str]:
    """Return every problem found in a config zip (empty list means it's fine).

    Args:
        data: Raw zip bytes.
        expected_sha256: Hex digest the zip must have (from S3 metadata).
        module_name: Device the config is for, e.g. ``arm1``.
        module_type: Module type of that device, e.g. ``arm``.
        schema_version: Schema version claimed by the S3 metadata.
    """
    problems: list[str] = []
    actual = hashlib.sha256(data).hexdigest()
    if expected_sha256 and actual != expected_sha256:
        problems.append(f"sha256 mismatch: metadata {expected_sha256[:12]}…, actual {actual[:12]}…")
    if len(data) > MAX_CONFIG_BYTES:
        problems.append(f"zip is {len(data)} bytes (max {MAX_CONFIG_BYTES})")

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [*problems, "not a valid zip file"]

    with archive:
        total = 0
        for info in archive.infolist():
            problems.extend(_entry_problems(info))
            total += info.file_size
        if total > MAX_CONFIG_BYTES:
            problems.append(f"uncompressed size {total} exceeds {MAX_CONFIG_BYTES}")
        if problems:
            return problems  # don't read contents of a suspicious archive
        problems.extend(_module_json_problems(archive, module_name, module_type, schema_version))
    return problems


def _entry_problems(info: zipfile.ZipInfo) -> list[str]:
    name = info.filename
    path = PurePosixPath(name)
    problems = []
    if name.startswith("/") or "\\" in name or ".." in path.parts:
        problems.append(f"unsafe path {name!r}")
    if stat.S_ISLNK(info.external_attr >> 16):
        problems.append(f"symlink {name!r}")
    if info.compress_size and info.file_size / info.compress_size > MAX_RATIO:
        problems.append(f"suspicious compression ratio for {name!r}")
    return problems


def _module_json_problems(
    archive: zipfile.ZipFile, module_name: str, module_type: str, schema_version: int | None
) -> list[str]:
    try:
        doc = json.loads(archive.read("module.json"))
    except KeyError:
        return ["module.json missing"]
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ["module.json is not valid JSON"]
    if not isinstance(doc, dict):
        return ["module.json must be a JSON object"]

    problems = []
    if doc.get("module_name") != module_name:
        problems.append(f"module.json is for {doc.get('module_name')!r}, not {module_name!r}")
    if doc.get("module_type") != module_type:
        problems.append(f"module.json type {doc.get('module_type')!r}, expected {module_type!r}")
    if schema_version is not None and doc.get("schema_version") != schema_version:
        problems.append(
            f"module.json schema_version {doc.get('schema_version')!r} != metadata {schema_version}"
        )
    if not isinstance(doc.get("hardware"), dict) or not doc["hardware"]:
        problems.append("module.json has no hardware section")
    return problems
