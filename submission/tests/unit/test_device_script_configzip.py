"""Device script rendering (injection safety), output parsing and config zip inspection."""

from __future__ import annotations

import hashlib
import json
import shlex

import pytest

from fleetctl.configzip import inspect_config_zip
from fleetctl.device_script import (
    MAX_CONFIG_BYTES,
    RegistryEndpoint,
    UnsafeValueError,
    parse_output,
    render_deploy,
    render_read_state,
)
from fleetctl.models import ConfigArtifact, ImageSpec
from tests.conftest import make_zip, parse_header

DIGEST = "sha256:" + "ab" * 32
IMAGE = ImageSpec("arm", "module-arm", "1.dkr.ecr.r.localhost:4566/module-arm", "1.1.0", DIGEST, 1)
CONFIG = ConfigArtifact(
    "cluster-a", "arm1", "1.1.0", "configs/x.zip", sha256="cd" * 32, schema_version=1
)
REGISTRY = RegistryEndpoint("http://floci:4566", "1.dkr.ecr.r.localhost:4566")


def _render(**overrides: object) -> str:
    kwargs: dict[str, object] = {
        "deployment_id": "dep-1",
        "module_name": "arm1",
        "image": IMAGE,
        "config": CONFIG,
        "config_url": "http://floci:4566/b/k.zip?X-Amz-Signature=abc&Expires=1",
        "registry": REGISTRY,
        "release": "1.1.0",
        "health_timeout_s": 5,
    }
    kwargs.update(overrides)
    return render_deploy(**kwargs)  # type: ignore[arg-type]


def test_render_injects_quoted_values_then_the_static_body() -> None:
    script = _render()
    env = parse_header(script)
    assert env["IMAGE_DIGEST"] == DIGEST
    assert env["CONFIG_URL"].endswith("Expires=1")
    assert env["MAX_CONFIG_BYTES"] == str(MAX_CONFIG_BYTES)
    assert "# fleetctl device-side deploy script" in script
    # the URL contains & and must be quoted so the shell does not background anything
    assert "CONFIG_URL='http://floci:4566/b/k.zip?X-Amz-Signature=abc&Expires=1'" in script


def test_render_keeps_current_artifacts_when_none_given() -> None:
    env = parse_header(
        _render(image=None, registry=None, config=None, config_url=None, release=None)
    )
    assert env["IMAGE_DIGEST"] == env["CONFIG_VERSION"] == env["RELEASE"] == ""


@pytest.mark.parametrize(
    "overrides",
    [
        {"module_name": "arm1; rm -rf /"},
        {"deployment_id": "$(reboot)"},
        {"release": "1.0.0`id`"},
        {"config_url": "http://x/'; reboot; '"},
        {"image": ImageSpec("arm", "module-arm", "h/module-arm", "1.0.0", "sha256:nothex", 1)},
        {"registry": RegistryEndpoint("http://floci:4566", "host with space")},
        {"config": ConfigArtifact("c", "arm1", "1.0.0", "k", sha256="zz", schema_version=1)},
    ],
)
def test_render_refuses_unsafe_values(overrides: dict[str, object]) -> None:
    with pytest.raises(UnsafeValueError):
        _render(**overrides)


def test_render_requires_registry_and_url() -> None:
    with pytest.raises(ValueError, match="registry"):
        _render(registry=None)
    with pytest.raises(ValueError, match="config_url"):
        _render(config_url=None)


def test_rendered_header_is_valid_shell_assignments() -> None:
    for line in _render().splitlines()[2:17]:
        name, value = line.split("=", 1)
        assert name.isupper()
        assert len(shlex.split(value)) == 1


def test_read_state_script() -> None:
    assert "FLEETCTL_STATE_BEGIN" in render_read_state()


def test_parse_output_success_with_state() -> None:
    out = (
        "noise\nFLEETCTL_STATE_BEGIN\n"
        + json.dumps({"image_tag": "1.1.0", "config_schema": "1"})
        + '\nFLEETCTL_STATE_END\nFLEETCTL_RESULT {"status": "success", "reason": "ok"}\n'
    )
    report = parse_output(out)
    assert (report.status, report.reason) == ("success", "ok")
    assert report.state is not None
    assert report.state.image_tag == "1.1.0"
    assert report.state.config_schema == 1


@pytest.mark.parametrize(
    ("stdout", "status", "reason"),
    [
        ("", "unknown", "no_result_line"),
        ("FLEETCTL_RESULT {not json", "unknown", "unparseable_result_line"),
        ('FLEETCTL_RESULT {"status": "failed"}', "unknown", "unparseable_result_line"),
    ],
)
def test_parse_output_without_valid_result(stdout: str, status: str, reason: str) -> None:
    report = parse_output(stdout)
    assert (report.status, report.reason) == (status, reason)


@pytest.mark.parametrize("block", ["{broken", "[1, 2]"])
def test_parse_output_ignores_bad_state_block(block: str) -> None:
    report = parse_output(f"FLEETCTL_STATE_BEGIN\n{block}\nFLEETCTL_STATE_END\n")
    assert report.state is None


def test_parse_probe_output() -> None:
    report = parse_output("FLEETCTL_SERVICE running\nFLEETCTL_HEALTH ok\n")
    assert (report.service, report.health) == ("running", "ok")


# ------------------------------------------------------------------------------------ config zips
GOOD_DOC = {"module_name": "arm1", "module_type": "arm", "schema_version": 1, "hardware": {"a": 1}}


def _inspect(data: bytes, *, sha: str | None = None, schema: int | None = 1) -> list[str]:
    return inspect_config_zip(
        data,
        expected_sha256=sha if sha is not None else hashlib.sha256(data).hexdigest(),
        module_name="arm1",
        module_type="arm",
        schema_version=schema,
    )


def test_good_zip_has_no_problems() -> None:
    assert _inspect(make_zip({"module.json": json.dumps(GOOD_DOC), "extra/x.txt": "x"})) == []


def test_checksum_mismatch() -> None:
    problems = _inspect(make_zip({"module.json": json.dumps(GOOD_DOC)}), sha="0" * 64)
    assert any("sha256 mismatch" in p for p in problems)


@pytest.mark.parametrize("name", ["../../etc/passwd", "/abs/file", "a\\b", "ok/../../x"])
def test_zip_slip_is_rejected(name: str) -> None:
    problems = _inspect(make_zip({"module.json": json.dumps(GOOD_DOC), name: "x"}))
    assert any("unsafe path" in p for p in problems)


def test_symlinks_are_rejected() -> None:
    data = make_zip(
        {"module.json": json.dumps(GOOD_DOC), "link": "/etc/shadow"}, symlinks=("link",)
    )
    assert any("symlink" in p for p in _inspect(data))


def test_zip_bombs_are_rejected() -> None:
    bomb = make_zip({"module.json": json.dumps(GOOD_DOC), "big": b"\0" * (MAX_CONFIG_BYTES + 1)})
    problems = _inspect(bomb)
    assert any("compression ratio" in p for p in problems)
    assert any("uncompressed size" in p for p in problems)


def test_oversized_and_invalid_archives() -> None:
    assert _inspect(b"x" * (MAX_CONFIG_BYTES + 1))[-2:] == [
        f"zip is {MAX_CONFIG_BYTES + 1} bytes (max {MAX_CONFIG_BYTES})",
        "not a valid zip file",
    ]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"README.txt": "x"}, "module.json missing"),
        ({"module.json": "{nope"}, "not valid JSON"),
        ({"module.json": "[1]"}, "must be a JSON object"),
        ({"module.json": json.dumps({**GOOD_DOC, "module_name": "arm2"})}, "is for 'arm2'"),
        ({"module.json": json.dumps({**GOOD_DOC, "module_type": "fluid"})}, "type 'fluid'"),
        ({"module.json": json.dumps({**GOOD_DOC, "schema_version": 2})}, "schema_version 2"),
        ({"module.json": json.dumps({**GOOD_DOC, "hardware": {}})}, "no hardware section"),
    ],
)
def test_module_json_problems(files: dict[str, str], expected: str) -> None:
    problems = _inspect(make_zip(files))
    assert any(expected in p for p in problems), problems


def test_schema_check_skipped_when_metadata_has_none() -> None:
    doc = {**GOOD_DOC, "schema_version": 7}
    assert _inspect(make_zip({"module.json": json.dumps(doc)}), schema=None) == []
