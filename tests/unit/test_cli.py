"""End-to-end CLI behaviour with Click's CliRunner (moto + fake devices)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from rich.console import Console

from fleetctl.cli import EXIT_UPDATES_AVAILABLE, App, cli
from fleetctl.settings import Settings
from tests.conftest import FakeDevices, Fleet

RELEASE = """
apiVersion: fleetctl/v1
kind: Release
cluster: cluster-a
version: {version}
modules:
  arm: {{image: {arm}, configs: {{arm1: 1.0.0, arm2: 1.0.0}}}}
  incubator: {{image: 1.0.0, configs: {{incubator1: 1.0.0}}}}
"""


@pytest.fixture
def run(fleet: Fleet, devices: FakeDevices, settings: Settings):  # type: ignore[no-untyped-def]
    def invoke(*args: str, input: str | None = None) -> Result:
        app = App(
            settings=settings,
            clients_override=fleet.clients,
            executor_override=devices,
            fetch=fleet.registry.fetch,
            console=Console(width=250, no_color=True),
            err=Console(stderr=True, width=250, no_color=True),
        )
        return CliRunner().invoke(cli, list(args), obj=app, input=input, catch_exceptions=False)

    return invoke


@pytest.fixture
def release_file(tmp_path: Path):  # type: ignore[no-untyped-def]
    def write(version: str = "1.0.0", arm: str = "1.0.0") -> str:
        path = tmp_path / f"{version}.yaml"
        path.write_text(RELEASE.format(version=version, arm=arm))
        return str(path)

    return write


def test_version_and_help() -> None:
    assert "fleetctl" in CliRunner().invoke(cli, ["--version"]).output
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "release" in result.output


def test_real_aws_is_refused_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLEETCTL_ENDPOINT_URL", "https://ec2.us-east-1.amazonaws.com")
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 1
    assert "--allow-real-aws" in result.output


def test_status_table_and_json(run, release_file) -> None:  # type: ignore[no-untyped-def]
    assert run("release", "deploy", release_file(), "--yes").exit_code == 0
    table = run("status")
    assert table.exit_code == 0
    assert "arm1" in table.output
    assert "1.0.0" in table.output
    data = json.loads(run("-o", "json", "status").stdout)
    assert {d["name"] for d in data["devices"]} == {"arm1", "arm2", "incubator1"}
    assert data["live"] is None


def test_status_live_and_updates(run, release_file, fleet: Fleet) -> None:  # type: ignore[no-untyped-def]
    run("release", "deploy", release_file(), "--yes")
    fleet.push_image("arm", "1.1.0")
    result = run("status", "--live", "--updates")
    assert "running/ok" in result.output
    assert "image 1.1.0" in result.output
    assert "up to date" in result.output


def test_status_unknown_cluster(run) -> None:  # type: ignore[no-untyped-def]
    result = run("--cluster", "nope", "status")
    assert result.exit_code == 1
    assert "No devices found in cluster 'nope'" in result.output


def test_artifacts_list_and_outdated(run, release_file, fleet: Fleet) -> None:  # type: ignore[no-untyped-def]
    listed = run("artifacts", "list")
    assert "module-arm" in listed.output
    assert "configs/cluster-a/arm1/1.0.0.zip" in listed.output
    only_arm = json.loads(run("-o", "json", "artifacts", "list", "--type", "arm").stdout)
    assert {c["module_name"] for c in only_arm["configs"]} == {"arm1", "arm2"}

    run("release", "deploy", release_file(), "--yes")
    up_to_date = run("artifacts", "outdated", "--exit-code")
    assert up_to_date.exit_code == 0
    assert "latest artifacts" in up_to_date.output

    fleet.push_image("arm", "1.1.0")
    outdated = run("artifacts", "outdated", "--exit-code")
    assert outdated.exit_code == EXIT_UPDATES_AVAILABLE
    assert "1.1.0" in outdated.output
    as_json = json.loads(run("-o", "json", "artifacts", "outdated").stdout)
    assert {u["device"] for u in as_json} == {"arm1", "arm2"}


def test_deploy_image_flow(run, release_file, fleet: Fleet) -> None:  # type: ignore[no-untyped-def]
    run("release", "deploy", release_file(), "--yes")
    fleet.push_image("arm", "1.1.0")

    dry = run("deploy", "image", "arm:1.1.0", "--to", "arm1", "--dry-run")
    assert dry.exit_code == 0
    assert "1.0.0 → 1.1.0" in dry.output
    assert "Dry run" in dry.output

    aborted = run("deploy", "image", "arm:1.1.0", "--all", input="n\n")
    assert aborted.exit_code == 1
    assert "Aborted" in aborted.output

    done = run("deploy", "image", "arm:1.1.0", "--all", input="y\n")
    assert done.exit_code == 0
    assert done.output.count("success") >= 2

    again = run("deploy", "image", "arm:1.1.0", "--all", "--yes")
    assert "Nothing to do" in again.output

    as_json = json.loads(run("-o", "json", "deploy", "image", "arm:1.1.0", "--all").stdout)
    assert as_json["outcomes"] == []


def test_deploy_image_errors(run, release_file, fleet: Fleet) -> None:  # type: ignore[no-untyped-def]
    run("release", "deploy", release_file(), "--yes")
    assert run("deploy", "image", "arm", "--all").exit_code == 2
    missing = run("deploy", "image", "arm:9.9.9", "--all", "--yes")
    assert missing.exit_code == 1
    assert "not found" in missing.output
    fleet.push_image("arm", "2.0.0", schema=2)
    incompatible = run("deploy", "image", "arm:2.0.0", "--all", "--yes")
    assert incompatible.exit_code == 1
    assert "needs config schema 2" in incompatible.output
    wrong_type = run("deploy", "image", "arm:1.0.0", "--to", "incubator1", "--yes")
    assert wrong_type.exit_code == 1
    assert "not deployable" in wrong_type.output


def test_deploy_config_failure_exits_1(
    run, release_file, fleet: Fleet, devices: FakeDevices
) -> None:  # type: ignore[no-untyped-def]
    run("release", "deploy", release_file(), "--yes")
    fleet.put_config("cluster-a", "arm1", "1.1.0", module_type="arm")
    fleet.put_config("cluster-a", "arm2", "1.1.0", module_type="arm")
    devices.failures[fleet.instances["cluster-a/arm2"]] = "unhealthy"
    result = run("deploy", "config", "1.1.0", "--type", "arm", "--yes")
    assert result.exit_code == 1
    assert "rolled_back" in result.output
    assert "hardware_section_missing" in result.output
    assert run("deploy", "config", "1.1.0", "--yes").exit_code == 1  # no selector


def test_release_validate_and_deploy_json(run, release_file, fleet: Fleet) -> None:  # type: ignore[no-untyped-def]
    valid = run("-o", "json", "release", "validate", release_file())
    assert json.loads(valid.stdout)["ok"] is True

    fleet.push_image("arm", "2.0.0", schema=2)
    bad = release_file("2.0.0", arm="2.0.0")
    invalid = run("release", "validate", bad, "--no-inspect")
    assert invalid.exit_code == 1
    assert "FAIL" in invalid.output
    refused = run("release", "deploy", bad, "--yes")
    assert refused.exit_code == 1
    assert "FAIL" in refused.output

    deployed = json.loads(run("-o", "json", "release", "deploy", release_file(), "--yes").stdout)
    assert {o["status"] for o in deployed["outcomes"]} == {"success"}
    dry = json.loads(
        run("-o", "json", "release", "deploy", release_file("1.0.1"), "--dry-run").stdout
    )
    assert dry["plan"]["kind"] == "release"


def test_history(run, release_file) -> None:  # type: ignore[no-untyped-def]
    run("release", "deploy", release_file(), "--yes")
    table = run("history", "--device", "arm1")
    assert "arm1" in table.output
    assert "release" in table.output
    entries = json.loads(run("-o", "json", "history").stdout)
    assert len(entries) == 3
    assert entries[0]["operator"]
