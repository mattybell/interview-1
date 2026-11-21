"""Settings (incl. the real-AWS guard), version ordering and model helpers."""

from __future__ import annotations

import pytest

from fleetctl import versions
from fleetctl.aws import AwsClients
from fleetctl.errors import UnsafeEndpointError
from fleetctl.models import DeployedState, ImageSpec
from fleetctl.settings import Settings, is_local_endpoint


# ------------------------------------------------------------------------------------ settings
@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://localhost:4566", True),
        ("http://127.0.0.1:4566", True),
        ("http://floci:4566", True),
        ("https://000000000000.dkr.ecr.us-east-1.localhost:4566", True),
        ("https://s3.us-east-1.amazonaws.com", False),
        ("http://localhost.evil.com", False),
        ("ftp://localhost", False),
        (None, False),
        ("", False),
    ],
)
def test_is_local_endpoint(url: str | None, local: bool) -> None:
    assert is_local_endpoint(url) is local


def test_from_env_defaults_point_at_floci() -> None:
    s = Settings.from_env({})
    assert s.endpoint_url == "http://localhost:4566"
    assert s.device_endpoint_url == "http://floci:4566"
    assert (s.bucket, s.table, s.cluster) == ("fleet-artifacts", "fleet-deployments", "cluster-a")
    assert s.command_timeout_s == 60
    s.assert_safe()


def test_from_env_reads_variables_and_overrides_win() -> None:
    env = {"FLEETCTL_CLUSTER": "cluster-b", "FLEETCTL_COMMAND_TIMEOUT": "9"}
    s = Settings.from_env(env, cluster="cluster-z", endpoint_url=None)
    assert s.cluster == "cluster-z"  # explicit override beats env
    assert s.command_timeout_s == 9
    assert s.endpoint_url == "http://localhost:4566"  # None override is ignored


def test_real_aws_is_refused_without_opt_in() -> None:
    s = Settings.from_env({"FLEETCTL_ENDPOINT_URL": "https://ec2.us-east-1.amazonaws.com"})
    with pytest.raises(UnsafeEndpointError, match="--allow-real-aws"):
        s.assert_safe()
    with pytest.raises(UnsafeEndpointError):
        AwsClients.from_settings(s)


def test_device_endpoint_is_also_guarded() -> None:
    s = Settings.from_env({"FLEETCTL_DEVICE_ENDPOINT_URL": "https://s3.amazonaws.com"})
    with pytest.raises(UnsafeEndpointError, match="device endpoint"):
        s.assert_safe()


def test_allow_real_aws_disables_the_guard() -> None:
    s = Settings.from_env({"FLEETCTL_ENDPOINT_URL": "https://x.amazonaws.com"}, allow_real_aws=True)
    s.assert_safe()


def test_client_factory_builds_every_client() -> None:
    clients = AwsClients.from_settings(Settings.from_env({}))
    assert clients.s3.meta.endpoint_url == "http://localhost:4566"
    assert clients.s3_device.meta.endpoint_url == "http://floci:4566"
    assert clients.ssm.meta.region_name == "us-east-1"


# ------------------------------------------------------------------------------------ versions
def test_parse_rejects_non_versions() -> None:
    assert versions.parse("1.2.0") is not None
    assert versions.parse("latest") is None
    assert versions.parse("") is None
    assert versions.parse(None) is None


def test_latest_is_semantic_not_lexical() -> None:
    assert versions.latest(["1.9.0", "1.10.0", "1.2.0", "latest"]) == "1.10.0"
    assert versions.latest([]) is None
    assert versions.latest(["nope"]) is None


def test_latest_skips_prereleases_unless_asked() -> None:
    tags = ["1.0.0", "2.0.0-rc.1"]
    assert versions.latest(tags) == "1.0.0"
    assert versions.latest(tags, include_prerelease=True) == "2.0.0-rc.1"


@pytest.mark.parametrize(
    ("candidate", "current", "newer"),
    [
        ("1.1.0", "1.0.0", True),
        ("1.0.0", "1.0.0", False),
        ("1.0.0", "1.1.0", False),
        ("1.0.0", None, True),
        ("1.0.0", "garbage", True),
        ("garbage", "1.0.0", False),
    ],
)
def test_is_newer(candidate: str, current: str | None, newer: bool) -> None:
    assert versions.is_newer(candidate, current) is newer


def test_sort_key_orders_invalid_first_then_semver() -> None:
    assert sorted(["1.10.0", "x", "1.2.0"], key=versions.sort_key) == ["x", "1.2.0", "1.10.0"]


# ------------------------------------------------------------------------------------ models
def test_deployed_state_round_trip_and_lenient_ints() -> None:
    state = DeployedState.from_mapping(
        {"image_tag": "1.0.0", "image_schema": "2", "config_schema": "x", "release": "", "z": "1"}
    )
    assert state.image_tag == "1.0.0"
    assert state.image_schema == 2
    assert state.config_schema is None  # unparseable -> None
    assert state.release is None  # empty -> None
    assert state.to_mapping() == {"image_tag": "1.0.0", "image_schema": "2"}
    assert DeployedState().is_empty
    assert not state.is_empty or state.image_digest is None


def test_image_spec_registry_host() -> None:
    spec = ImageSpec("arm", "module-arm", "1.dkr.ecr.r.localhost:4566/module-arm", "1.0.0", "d", 1)
    assert spec.registry_host == "1.dkr.ecr.r.localhost:4566"
