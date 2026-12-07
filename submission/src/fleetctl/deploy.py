"""Deployment planning and execution.

A deploy is always ``plan → (dry-run | confirm) → execute``:

* **Plan**: pure functions. Pick devices, pin artifacts to digests/checksums, check
  image↔config compatibility and drop devices already at the target (idempotency).
* **Execute**: :class:`Deployer` works through the plan in batches of ``max_parallel``.
  For each batch it takes per-device locks, sends the device script over SSM, records each
  device's reported state (EC2 tags) and history (DynamoDB), then releases the locks. It
  stops at the first failing batch. With ``rollback_on_failure`` (used for releases) it then
  rolls every device that already succeeded back to its previous versions, which makes the
  release all-or-nothing.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from fleetctl import inventory
from fleetctl.device_script import RegistryEndpoint, parse_output, render_deploy
from fleetctl.errors import FleetctlError, IncompatibleError, LockError, SelectionError
from fleetctl.executor import CommandResult
from fleetctl.ledger import HistoryEntry, Ledger, utc_now_iso
from fleetctl.models import ConfigArtifact, DeployedState, DeployKind, Device, ImageSpec
from fleetctl.settings import Settings, is_local_endpoint

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client

    from fleetctl.artifacts import ArtifactStore
    from fleetctl.executor import DeviceExecutor

OutcomeStatus = Literal["success", "rolled_back", "failed", "skipped", "unchanged", "locked"]

#: Statuses a device script can report (anything else means the script didn't finish).
_DEVICE_STATUSES: dict[str, OutcomeStatus] = {
    "success": "success",
    "rolled_back": "rolled_back",
    "failed": "failed",
}


def new_deployment_id(now: datetime | None = None) -> str:
    """Return a unique, time-sortable deployment id like ``dep-20261121T101500-a1b2c3``."""
    now = now or datetime.now(UTC)
    return f"dep-{now:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


@dataclass(frozen=True)
class PlanItem:
    """What one device should end up running. None means "keep what it has"."""

    device: Device
    image: ImageSpec | None = None
    config: ConfigArtifact | None = None
    release: str | None = None

    @property
    def image_changes(self) -> bool:
        """True if the image digest would change."""
        return self.image is not None and self.image.digest != self.device.deployed.image_digest

    @property
    def config_changes(self) -> bool:
        """True if the config version (or its content) would change."""
        if self.config is None:
            return False
        deployed = self.device.deployed
        return (
            self.config.version != deployed.config_version
            or self.config.sha256 != deployed.config_sha256
        )

    @property
    def is_noop(self) -> bool:
        """True if the device already runs exactly this (idempotent re-deploys)."""
        release_changes = self.release is not None and self.release != self.device.deployed.release
        return not (self.image_changes or self.config_changes or release_changes)


@dataclass(frozen=True)
class DeployPlan:
    """An ordered, validated set of per-device changes."""

    deployment_id: str
    cluster: str
    kind: DeployKind
    items: tuple[PlanItem, ...]

    @property
    def changes(self) -> list[PlanItem]:
        """Items that actually change something."""
        return [i for i in self.items if not i.is_noop]


@dataclass(frozen=True)
class DeviceOutcome:
    """Result of deploying to one device."""

    device: Device
    status: OutcomeStatus
    reason: str = ""
    state: DeployedState | None = None


@dataclass
class DeployReport:
    """Everything that happened during :meth:`Deployer.execute`."""

    plan: DeployPlan
    outcomes: list[DeviceOutcome] = field(default_factory=list)
    rollback: list[DeviceOutcome] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True if every device ended up at its target."""
        return all(o.status in {"success", "unchanged"} for o in self.outcomes)


# ---------------------------------------------------------------------------------- planning
def compatibility_problems(items: Iterable[PlanItem]) -> list[str]:
    """Find image/config combinations that would not work on a device.

    The check is "image's required config schema == config's schema". It uses the target
    artifact where one is being deployed and the device's current state otherwise.

    Returns:
        Human-readable problems (empty if everything is compatible).
    """
    problems: list[str] = []
    for item in items:
        dev = item.device
        if item.image is not None and item.image.module_type != dev.module_type:
            problems.append(
                f"{dev.name}: is a {dev.module_type} module, image is for {item.image.module_type}"
            )
        if item.config is not None and item.config.module_type not in (None, dev.module_type):
            problems.append(
                f"{dev.name}: config {item.config.version} is for a "
                f"{item.config.module_type} module"
            )
        needs = item.image.config_schema if item.image else dev.deployed.image_schema
        has = item.config.schema_version if item.config else dev.deployed.config_schema
        if needs is None or has is None:
            if item.image is None or item.config is None:
                problems.append(
                    f"{dev.name}: current versions unknown; deploy a release first (baseline)"
                )
            continue
        if needs != has:
            image_desc = item.image.tag if item.image else dev.deployed.image_tag
            config_desc = item.config.version if item.config else dev.deployed.config_version
            problems.append(
                f"{dev.name}: image {image_desc} needs config schema {needs}, "
                f"but config {config_desc} has schema {has}"
            )
    return problems


def plan_image(
    devices: Sequence[Device], image: ImageSpec, *, deployment_id: str | None = None
) -> DeployPlan:
    """Plan deploying one image to some devices (keeping their configs).

    Raises:
        SelectionError: A device is a different module type than the image.
        IncompatibleError: The image needs a config schema a device's config doesn't have.
    """
    wrong = [d.name for d in devices if d.module_type != image.module_type]
    if wrong:
        raise SelectionError(
            f"{image.repository}:{image.tag} is a {image.module_type} image; "
            f"not deployable to {', '.join(wrong)}"
        )
    items = tuple(PlanItem(device=d, image=image) for d in devices)
    if problems := compatibility_problems(items):
        raise IncompatibleError(problems)
    return DeployPlan(deployment_id or new_deployment_id(), _cluster_of(devices), "image", items)


def plan_config(
    devices: Sequence[Device],
    configs: Mapping[str, ConfigArtifact],
    *,
    deployment_id: str | None = None,
) -> DeployPlan:
    """Plan deploying per-device configs (keeping their images).

    Args:
        devices: Target devices.
        configs: Config to deploy, by device name. Every device must have one.
        deployment_id: Use this id instead of generating one.

    Raises:
        SelectionError: A device has no config in ``configs``.
        IncompatibleError: A config's schema doesn't match the device's current image.
    """
    missing = [d.name for d in devices if d.name not in configs]
    if missing:
        raise SelectionError(f"No config given for: {', '.join(missing)}")
    items = tuple(PlanItem(device=d, config=configs[d.name]) for d in devices)
    if problems := compatibility_problems(items):
        raise IncompatibleError(problems)
    return DeployPlan(deployment_id or new_deployment_id(), _cluster_of(devices), "config", items)


def _cluster_of(devices: Sequence[Device]) -> str:
    clusters = {d.cluster for d in devices}
    if len(clusters) != 1:
        raise SelectionError(f"A deployment must target exactly one cluster, got {clusters}")
    return clusters.pop()


def _chunks(items: Sequence[PlanItem], size: int) -> list[Sequence[PlanItem]]:
    size = max(1, size)
    return [items[i : i + size] for i in range(0, len(items), size)]


# ---------------------------------------------------------------------------------- execution
class Deployer:
    """Executes :class:`DeployPlan` objects against real devices.

    Args:
        ec2: EC2 client (tags mirror device state).
        store: Artifact store (presigned URLs; resolving previous versions for rollback).
        ledger: Locks and history.
        executor: Runs scripts on devices.
        settings: Runtime settings (timeouts, device endpoint).
        operator: Who is deploying (recorded in history and locks).
        on_event: Optional progress callback, called with one line of text per event.
    """

    def __init__(
        self,
        *,
        ec2: EC2Client,
        store: ArtifactStore,
        ledger: Ledger,
        executor: DeviceExecutor,
        settings: Settings,
        operator: str,
        on_event: Callable[[str], None] | None = None,
    ) -> None:
        self._ec2 = ec2
        self._store = store
        self._ledger = ledger
        self._executor = executor
        self._settings = settings
        self._operator = operator
        self._emit = on_event or (lambda _msg: None)

    def execute(
        self, plan: DeployPlan, *, max_parallel: int = 4, atomic: bool = False
    ) -> DeployReport:
        """Run a plan.

        Args:
            plan: The plan to run.
            max_parallel: Devices updated concurrently per batch.
            atomic: All-or-nothing (used for releases). Every device is locked *before* any
                is touched, so a concurrent operator aborts the release cleanly. If any
                device then fails, every device that already succeeded is rolled back.

        Returns:
            A :class:`DeployReport` with one outcome per plan item.
        """
        report = DeployReport(plan=plan)
        report.outcomes.extend(
            DeviceOutcome(i.device, "unchanged", "already at target", i.device.deployed)
            for i in plan.items
            if i.is_noop
        )
        changes = plan.changes
        held: list[PlanItem] = []
        try:
            if atomic:
                blocked = self._lock_all(plan.deployment_id, changes, held)
                if blocked is not None:
                    report.outcomes.append(blocked)
                    report.outcomes.extend(
                        DeviceOutcome(i.device, "skipped", "aborted before any change")
                        for i in changes
                        if i.device.name != blocked.device.name
                    )
                    return self._sorted(report)

            failed = False
            for batch in _chunks(changes, max_parallel):
                if failed:
                    report.outcomes.extend(
                        DeviceOutcome(i.device, "skipped", "stopped after earlier failure")
                        for i in batch
                    )
                    continue
                self._emit(f"batch: {', '.join(i.device.name for i in batch)}")
                outcomes = self._run_batch(
                    plan.deployment_id, plan.cluster, plan.kind, batch, prelocked=atomic
                )
                report.outcomes.extend(outcomes)
                failed = any(o.status != "success" for o in outcomes)

            if failed and atomic:
                self._rollback(plan, report)
        finally:
            for item in held:
                self._ledger.release(item.device.instance_id, deployment_id=plan.deployment_id)
        return self._sorted(report)

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _sorted(report: DeployReport) -> DeployReport:
        order = {i.device.name: n for n, i in enumerate(report.plan.items)}
        report.outcomes.sort(key=lambda o: order.get(o.device.name, 0))
        return report

    def _lock_all(
        self, deployment_id: str, items: Sequence[PlanItem], held: list[PlanItem]
    ) -> DeviceOutcome | None:
        """Lock every device; on the first conflict return a ``locked`` outcome for it.

        Successfully locked items are appended to ``held`` so the caller always releases them.
        """
        for item in items:
            try:
                self._ledger.acquire(
                    item.device.instance_id, deployment_id=deployment_id, operator=self._operator
                )
            except LockError as exc:
                self._emit(f"  {item.device.name}: locked; aborting before any change")
                return DeviceOutcome(item.device, "locked", str(exc))
            held.append(item)
        return None

    def _run_batch(
        self,
        deployment_id: str,
        cluster: str,
        kind: DeployKind,
        batch: Sequence[PlanItem],
        *,
        prelocked: bool = False,
    ) -> list[DeviceOutcome]:
        outcomes: list[DeviceOutcome] = []
        ready: list[PlanItem] = []
        locked_here: list[PlanItem] = []
        try:
            for item in batch:
                if item.device.ec2_state != "running":
                    outcome = DeviceOutcome(
                        item.device, "failed", f"device is {item.device.ec2_state}"
                    )
                    outcomes.append(self._finish(deployment_id, cluster, kind, item, outcome))
                    continue
                if not prelocked:
                    try:
                        self._ledger.acquire(
                            item.device.instance_id,
                            deployment_id=deployment_id,
                            operator=self._operator,
                        )
                    except LockError as exc:
                        outcomes.append(DeviceOutcome(item.device, "locked", str(exc)))
                        self._emit(f"  {item.device.name}: locked")
                        continue
                    locked_here.append(item)
                ready.append(item)

            scripts = {i.device.instance_id: self._render(deployment_id, i) for i in ready}
            results = (
                self._executor.run_many(
                    scripts,
                    timeout_s=self._settings.command_timeout_s,
                    comment=f"fleetctl {kind} {deployment_id}",
                )
                if scripts
                else {}
            )
            for item in ready:
                outcome = self._interpret(item, results[item.device.instance_id])
                if outcome.state is not None:
                    inventory.record_state(self._ec2, item.device, outcome.state)
                outcomes.append(self._finish(deployment_id, cluster, kind, item, outcome))
        finally:
            for item in locked_here:
                self._ledger.release(item.device.instance_id, deployment_id=deployment_id)
        return outcomes

    def _finish(
        self,
        deployment_id: str,
        cluster: str,
        kind: DeployKind,
        item: PlanItem,
        outcome: DeviceOutcome,
    ) -> DeviceOutcome:
        """Record history for one device and report progress."""
        self._record(deployment_id, cluster, kind, item, outcome)
        suffix = f" ({outcome.reason})" if outcome.status != "success" else ""
        self._emit(f"  {item.device.name}: {outcome.status}{suffix}")
        return outcome

    def _render(self, deployment_id: str, item: PlanItem) -> str:
        return render_deploy(
            deployment_id=deployment_id,
            module_name=item.device.name,
            image=item.image if item.image_changes else None,
            config=item.config if item.config_changes else None,
            config_url=(
                self._store.presign_config(item.config)
                if item.config and item.config_changes
                else None
            ),
            registry=self._registry_for(item.image) if item.image else None,
            release=item.release,
            health_timeout_s=self._settings.health_timeout_s,
        )

    def _registry_for(self, image: ImageSpec) -> RegistryEndpoint:
        """Registry URL as seen from the device.

        On Floci the device reaches the registry through the emulator endpoint with the
        registry's hostname in the ``Host`` header. On AWS it is simply ``https://<host>``.
        """
        device_url = self._settings.device_endpoint_url
        if device_url and is_local_endpoint(device_url):
            return RegistryEndpoint(url=device_url.rstrip("/"), host=image.registry_host)
        return RegistryEndpoint(url=f"https://{image.registry_host}", host=image.registry_host)

    @staticmethod
    def _interpret(item: PlanItem, result: CommandResult) -> DeviceOutcome:
        device_report = parse_output(result.stdout)
        status = _DEVICE_STATUSES.get(device_report.status)
        if status is not None:
            return DeviceOutcome(item.device, status, device_report.reason, device_report.state)
        tail = (result.stderr.strip().splitlines() or [""])[-1][:200]
        return DeviceOutcome(
            item.device,
            "failed",
            f"command {result.status} (exit {result.exit_code}) {tail}".strip(),
            device_report.state,
        )

    def _record(
        self,
        deployment_id: str,
        cluster: str,
        kind: DeployKind,
        item: PlanItem,
        outcome: DeviceOutcome,
    ) -> None:
        before = item.device.deployed
        self._ledger.record(
            HistoryEntry(
                timestamp=utc_now_iso(),
                deployment_id=deployment_id,
                cluster=cluster,
                device=item.device.name,
                kind=kind,
                status=outcome.status,
                reason=outcome.reason,
                operator=self._operator,
                image_from=before.image_tag or "",
                image_to=item.image.tag if item.image_changes and item.image else "",
                config_from=before.config_version or "",
                config_to=item.config.version if item.config_changes and item.config else "",
                release=item.release or "",
            )
        )

    def _rollback(self, plan: DeployPlan, report: DeployReport) -> None:
        """Return every device that succeeded in ``plan`` to its pre-plan versions."""
        succeeded = [o for o in report.outcomes if o.status == "success"]
        if not succeeded:
            return
        self._emit(f"rolling back {len(succeeded)} device(s) to keep the release all-or-nothing")
        items_by_name = {i.device.name: i for i in plan.items}
        rollback_items: list[PlanItem] = []
        for outcome in succeeded:
            original = items_by_name[outcome.device.name]
            before = original.device.deployed
            if before.is_empty or not before.image_tag or not before.config_version:
                report.rollback.append(
                    DeviceOutcome(outcome.device, "failed", "no previous version to roll back to")
                )
                continue
            try:
                image = self._store.resolve_image(original.device.module_type, before.image_tag)
                config = self._store.resolve_config(
                    plan.cluster, original.device.name, before.config_version
                )
            except FleetctlError as exc:
                report.rollback.append(DeviceOutcome(outcome.device, "failed", str(exc)))
                continue
            # The device now runs the new versions; plan relative to that.
            current = replace(original.device, deployed=outcome.state or DeployedState())
            rollback_items.append(
                PlanItem(device=current, image=image, config=config, release=before.release)
            )

        # Locks are still held by the release (atomic mode), so the rollback runs pre-locked, and
        # in one batch: getting back to a consistent state quickly matters more than pacing.
        if rollback_items:
            report.rollback.extend(
                self._run_batch(
                    f"{plan.deployment_id}-rb",
                    plan.cluster,
                    "rollback",
                    rollback_items,
                    prelocked=True,
                )
            )
        restored = {o.device.name: o.state for o in report.rollback if o.status == "success"}
        report.outcomes = [
            replace(
                o,
                status="rolled_back",
                reason="release aborted; restored previous versions",
                state=restored[o.device.name],
            )
            if o.device.name in restored
            else o
            for o in report.outcomes
        ]
