"""Command-line interface.

This layer only parses arguments, calls the service modules and renders results. Exit codes:

* ``0``: success
* ``1``: an operation failed (deploy failure, validation failure, missing artifact, ...)
* ``2``: usage error (bad flags or arguments)
* ``100``: ``artifacts outdated --exit-code`` found updates (like ``dnf check-update``)
"""

from __future__ import annotations

import getpass
import os
import sys
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import TYPE_CHECKING, Any

import click
from rich.console import Console

from fleetctl import __version__, inventory, render
from fleetctl.artifacts import ArtifactStore, Fetcher, http_get
from fleetctl.aws import AwsClients
from fleetctl.deploy import Deployer, DeployPlan, plan_config, plan_image
from fleetctl.errors import FleetctlError, SelectionError
from fleetctl.executor import DeviceExecutor, SsmExecutor
from fleetctl.ledger import Ledger
from fleetctl.models import Device
from fleetctl.releases import load_manifest, plan_release, validate_release
from fleetctl.settings import Settings

if TYPE_CHECKING:
    from collections.abc import Callable

EXIT_UPDATES_AVAILABLE = 100


@dataclass
class App:
    """Wires settings to clients and services. Tests build one with fakes injected.

    Args:
        settings: Runtime settings.
        output: ``table`` or ``json``.
        clients: Pre-built AWS clients (default: created from settings on first use).
        executor: Device executor (default: SSM).
        fetch: Blob downloader for image labels (default: HTTP).
        console: Where tables go (stdout).
        err: Where progress and errors go (stderr).
    """

    settings: Settings
    output: str = "table"
    clients_override: AwsClients | None = None
    executor_override: DeviceExecutor | None = None
    fetch: Fetcher = http_get
    console: Console = field(default_factory=lambda: Console(soft_wrap=False))
    err: Console = field(default_factory=lambda: Console(stderr=True))

    @cached_property
    def clients(self) -> AwsClients:
        """AWS clients (created lazily so ``--help`` never touches the network)."""
        return self.clients_override or AwsClients.from_settings(self.settings)

    @cached_property
    def store(self) -> ArtifactStore:
        """Artifact store."""
        c = self.clients
        return ArtifactStore(c.ecr, c.s3, c.s3_device, self.settings.bucket, fetch=self.fetch)

    @cached_property
    def ledger(self) -> Ledger:
        """Locks and history."""
        return Ledger(self.clients.dynamodb, self.settings.table)

    @cached_property
    def executor(self) -> DeviceExecutor:
        """Device executor."""
        return self.executor_override or SsmExecutor(self.clients.ssm)

    def devices(self, cluster: str | None = None) -> list[Device]:
        """Devices in a cluster (default: the configured one)."""
        return inventory.list_devices(self.clients.ec2, cluster or self.settings.cluster)

    def deployer(self) -> Deployer:
        """A deployer that streams progress to stderr."""
        return Deployer(
            ec2=self.clients.ec2,
            store=self.store,
            ledger=self.ledger,
            executor=self.executor,
            settings=self.settings,
            operator=os.environ.get("FLEETCTL_OPERATOR") or getpass.getuser(),
            on_event=lambda msg: self.err.print(f"[dim]{msg}[/dim]"),
        )

    @property
    def json(self) -> bool:
        """True when ``--output json`` was requested."""
        return self.output == "json"

    def show(self, table: Any, data: Any) -> None:
        """Print a Rich table, or ``data`` as JSON in json mode."""
        if self.json:
            click.echo(render.to_json(data))
        else:
            self.console.print(table)


pass_app = click.make_pass_decorator(App)


class FleetctlGroup(click.Group):
    """Click group that turns :class:`FleetctlError` into a clean one-line error (exit 1)."""

    def invoke(self, ctx: click.Context) -> Any:
        """Invoke the command, mapping expected errors to ``click.ClickException``."""
        try:
            return super().invoke(ctx)
        except FleetctlError as exc:
            raise click.ClickException(str(exc)) from exc


def _csv(_ctx: click.Context, _param: click.Parameter, value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


@click.group(cls=FleetctlGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="fleetctl")
@click.option("--cluster", envvar="FLEETCTL_CLUSTER", help="Cluster to operate on.")
@click.option(
    "--output",
    "-o",
    type=click.Choice(["table", "json"]),
    default="table",
    show_default=True,
    help="Output format.",
)
@click.option("--endpoint-url", envvar="FLEETCTL_ENDPOINT_URL", help="AWS endpoint (Floci).")
@click.option(
    "--allow-real-aws",
    is_flag=True,
    help="Allow a non-local endpoint. Without it fleetctl only talks to an emulator.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    cluster: str | None,
    output: str,
    endpoint_url: str | None,
    allow_real_aws: bool,
) -> None:
    """fleetctl: keep robotic clusters up to date.

    Discover module service images (ECR) and config zips (S3), see what every module
    server runs, and deploy single artifacts or whole validated releases.
    """
    if isinstance(ctx.obj, App):  # injected by tests
        ctx.obj.output = output
        if cluster:
            ctx.obj.settings = replace(ctx.obj.settings, cluster=cluster)
        return
    settings = Settings.from_env(
        cluster=cluster,
        endpoint_url=endpoint_url,
        allow_real_aws=allow_real_aws or None,
    )
    ctx.obj = App(settings=settings, output=output)


# ---------------------------------------------------------------------------------- status
@cli.command()
@click.option("--live", is_flag=True, help="Ask each device directly (SSM) and flag drift.")
@click.option("--updates", is_flag=True, help="Also show which devices have newer artifacts.")
@pass_app
def status(app: App, live: bool, updates: bool) -> None:
    """Show which versions are deployed on each device."""
    devices = app.devices()
    if not devices:
        raise SelectionError(f"No devices found in cluster {app.settings.cluster!r}")
    live_states = inventory.probe_devices(app.executor, devices) if live else None
    found_updates = app.store.find_updates(devices) if updates else None
    app.show(
        render.devices_table(devices, live=live_states, updates=found_updates),
        {"devices": devices, "live": live_states, "updates": found_updates},
    )


# ---------------------------------------------------------------------------------- artifacts
@cli.group()
def artifacts() -> None:
    """Discover published images and configs."""


@artifacts.command("list")
@click.option("--type", "module_type", help="Only this module type.")
@pass_app
def artifacts_list(app: App, module_type: str | None) -> None:
    """List every published image tag and config version."""
    images = app.store.list_images([module_type] if module_type else None)
    configs = app.store.list_configs(app.settings.cluster)
    if module_type:
        names = {d.name for d in app.devices() if d.module_type == module_type}
        configs = [c for c in configs if c.module_name in names]
    if app.json:
        click.echo(render.to_json({"images": images, "configs": configs}))
        return
    app.console.print(render.images_table(images))
    app.console.print(render.configs_table(configs))


@artifacts.command("outdated")
@click.option("--include-prerelease", is_flag=True, help="Offer -rc/-beta versions as updates.")
@click.option(
    "--exit-code",
    is_flag=True,
    help=f"Exit {EXIT_UPDATES_AVAILABLE} if any update is available (for cron/CI).",
)
@pass_app
def artifacts_outdated(app: App, include_prerelease: bool, exit_code: bool) -> None:
    """Identify devices for which newer artifacts are available."""
    found = app.store.find_updates(app.devices(), include_prerelease=include_prerelease)
    if app.json:
        click.echo(render.to_json(found))
    elif found:
        app.console.print(render.updates_table(found))
    else:
        app.console.print("[green]Every device runs the latest artifacts.[/green]")
    if found and exit_code:
        sys.exit(EXIT_UPDATES_AVAILABLE)


# ---------------------------------------------------------------------------------- deploy
def _deploy_options(func: Callable[..., Any]) -> Callable[..., Any]:
    func = click.option("--dry-run", is_flag=True, help="Show the plan and exit.")(func)
    func = click.option("--yes", "-y", is_flag=True, help="Don't ask for confirmation.")(func)
    return click.option(
        "--max-parallel",
        type=click.IntRange(1, 50),
        default=4,
        show_default=True,
        help="Devices updated concurrently per batch.",
    )(func)


def _run_plan(
    app: App,
    plan: DeployPlan,
    *,
    dry_run: bool,
    yes: bool,
    max_parallel: int,
    atomic: bool = False,
) -> None:
    if not app.json:
        app.console.print(render.plan_table(plan))
    if not plan.changes:
        app.err.print("[green]Nothing to do: every device is already at the target.[/green]")
        if app.json:
            click.echo(render.to_json({"plan": plan, "outcomes": []}))
        return
    if dry_run:
        if app.json:
            click.echo(render.to_json({"plan": plan}))
        else:
            app.err.print(f"[yellow]Dry run: {len(plan.changes)} device(s) would change.[/yellow]")
        return
    if not yes:
        click.confirm(f"Deploy to {len(plan.changes)} device(s)?", abort=True, err=True)

    report = app.deployer().execute(plan, max_parallel=max_parallel, atomic=atomic)
    app.show(render.report_table(report), report)
    if not report.ok:
        raise click.exceptions.Exit(1)


@cli.group()
def deploy() -> None:
    """Deploy an image or a config to one or more devices."""


@deploy.command("image")
@click.argument("ref", metavar="TYPE:VERSION")
@click.option("--to", "names", callback=_csv, help="Comma-separated device names.")
@click.option("--all", "select_all", is_flag=True, help="Every device of TYPE in the cluster.")
@_deploy_options
@pass_app
def deploy_image(
    app: App,
    ref: str,
    names: list[str] | None,
    select_all: bool,
    dry_run: bool,
    yes: bool,
    max_parallel: int,
) -> None:
    """Deploy module service image TYPE:VERSION (e.g. ``arm:1.1.0``).

    Each device keeps its current config. The deploy is refused if the image needs a different
    config schema than a device currently has.
    """
    module_type, sep, version = ref.partition(":")
    if not sep or not module_type or not version:
        raise click.BadParameter("expected TYPE:VERSION, e.g. arm:1.1.0", param_hint="REF")
    devices = (
        [d for d in app.devices() if d.module_type == module_type] if select_all else app.devices()
    )
    targets = inventory.select_devices(devices, names=names, select_all=select_all)
    image = app.store.resolve_image(module_type, version)
    plan = plan_image(targets, image)
    _run_plan(app, plan, dry_run=dry_run, yes=yes, max_parallel=max_parallel)


@deploy.command("config")
@click.argument("version")
@click.option("--to", "names", callback=_csv, help="Comma-separated device names.")
@click.option("--type", "module_type", help="Every device of this module type.")
@click.option("--all", "select_all", is_flag=True, help="Every device in the cluster.")
@_deploy_options
@pass_app
def deploy_config(
    app: App,
    version: str,
    names: list[str] | None,
    module_type: str | None,
    select_all: bool,
    dry_run: bool,
    yes: bool,
    max_parallel: int,
) -> None:
    """Deploy config VERSION to devices (each device gets its own config at that version)."""
    targets = inventory.select_devices(
        app.devices(), names=names, module_type=module_type, select_all=select_all
    )
    configs = {
        d.name: app.store.resolve_config(app.settings.cluster, d.name, version) for d in targets
    }
    plan = plan_config(targets, configs)
    _run_plan(app, plan, dry_run=dry_run, yes=yes, max_parallel=max_parallel)


# ---------------------------------------------------------------------------------- release
@cli.group()
def release() -> None:
    """Validate and deploy releases (collections of artifacts deployed as a unit)."""


@release.command("validate")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--no-inspect", is_flag=True, help="Skip downloading and inspecting config zip contents."
)
@pass_app
def release_validate(app: App, manifest: str, no_inspect: bool) -> None:
    """Check that MANIFEST is complete, consistent and deployable."""
    parsed = load_manifest(manifest)
    validation = validate_release(
        parsed, app.devices(parsed.cluster), app.store, inspect_contents=not no_inspect
    )
    app.show(
        render.validation_table(validation),
        {"ok": validation.ok, "checks": validation.checks},
    )
    if not validation.ok:
        raise click.exceptions.Exit(1)


@release.command("deploy")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
@_deploy_options
@pass_app
def release_deploy(app: App, manifest: str, dry_run: bool, yes: bool, max_parallel: int) -> None:
    """Validate MANIFEST, then deploy it all-or-nothing.

    If any device fails, every device already updated by this release is rolled back to the
    versions it had before.
    """
    parsed = load_manifest(manifest)
    validation = validate_release(parsed, app.devices(parsed.cluster), app.store)
    if not validation.ok:
        app.show(render.validation_table(validation), {"ok": False, "checks": validation.checks})
        raise click.exceptions.Exit(1)
    plan = plan_release(validation)
    _run_plan(app, plan, dry_run=dry_run, yes=yes, max_parallel=max_parallel, atomic=True)


# ---------------------------------------------------------------------------------- history
@cli.command()
@click.option("--device", help="Only this device.")
@click.option("--limit", type=click.IntRange(1, 500), default=20, show_default=True)
@pass_app
def history(app: App, device: str | None, limit: int) -> None:
    """Show recent deployments (audit log)."""
    entries = app.ledger.history(app.settings.cluster, device=device, limit=limit)
    app.show(render.history_table(entries), entries)


def main() -> None:
    """Console-script entry point."""
    cli(prog_name="fleetctl")
