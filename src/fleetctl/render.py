"""Presentation: Rich tables for humans, JSON for scripts. No AWS calls, no business logic."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from rich.table import Table
from rich.text import Text

from fleetctl.deploy import DeployPlan, DeployReport, DeviceOutcome
from fleetctl.inventory import LiveState
from fleetctl.ledger import HistoryEntry
from fleetctl.models import ConfigArtifact, Device, ImageArtifact, Update
from fleetctl.releases import ReleaseValidation

_STATUS_STYLE = {
    "success": "green",
    "unchanged": "dim",
    "rolled_back": "yellow",
    "skipped": "dim yellow",
    "locked": "magenta",
    "failed": "bold red",
}


def short_digest(digest: str | None) -> str:
    """``sha256:abcdef…`` → ``abcdef123456``."""
    return digest.removeprefix("sha256:")[:12] if digest else "-"


def _dash(value: object) -> str:
    return "-" if value in (None, "") else str(value)


def to_json(value: Any) -> str:
    """Serialise dataclasses, pydantic models and datetimes to pretty JSON."""

    def default(obj: Any) -> Any:
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return dataclasses.asdict(obj)
        if isinstance(obj, datetime):
            return obj.isoformat()
        if hasattr(obj, "model_dump"):
            return obj.model_dump(by_alias=True)
        raise TypeError(f"not JSON serialisable: {type(obj).__name__}")

    return json.dumps(value, default=default, indent=2, sort_keys=False)


def devices_table(
    devices: Sequence[Device],
    *,
    live: Sequence[LiveState] | None = None,
    updates: Sequence[Update] | None = None,
) -> Table:
    """Table of devices and the versions they run (``fleetctl status``)."""
    table = Table(title="Devices", title_justify="left", header_style="bold")
    for col in ("DEVICE", "TYPE", "INSTANCE", "IMAGE", "DIGEST", "CONFIG", "RELEASE", "DEPLOYED"):
        table.add_column(col)
    if live is not None:
        table.add_column("SERVICE")
        table.add_column("DRIFT")
    if updates is not None:
        table.add_column("UPDATES")

    live_by_name = {ls.device.name: ls for ls in live or []}
    updates_by_name: dict[str, list[str]] = {}
    for u in updates or []:
        updates_by_name.setdefault(u.device, []).append(f"{u.kind} {u.latest}")

    for d in devices:
        row: list[str | Text] = [
            d.name,
            d.module_type,
            d.instance_id,
            _dash(d.deployed.image_tag),
            short_digest(d.deployed.image_digest),
            _dash(d.deployed.config_version),
            _dash(d.deployed.release),
            _dash(d.deployed.deployed_at),
        ]
        if live is not None:
            ls = live_by_name.get(d.name)
            if ls is None or not ls.reachable or ls.report is None:
                row += [Text("unreachable", style="red"), "-"]
            else:
                healthy = ls.report.service == "running" and ls.report.health == "ok"
                row.append(
                    Text(
                        f"{ls.report.service}/{ls.report.health}",
                        style="green" if healthy else "red",
                    )
                )
                row.append(Text("; ".join(ls.drift), style="yellow") if ls.drift else "-")
        if updates is not None:
            pending = updates_by_name.get(d.name)
            row.append(
                Text(", ".join(pending), style="cyan")
                if pending
                else Text("up to date", style="dim")
            )
        table.add_row(*row)
    return table


def images_table(images: Sequence[ImageArtifact]) -> Table:
    """Table of images in ECR."""
    table = Table(title="Images (ECR)", title_justify="left", header_style="bold")
    for col in ("TYPE", "REPOSITORY", "TAG", "DIGEST", "PUSHED"):
        table.add_column(col)
    for i in images:
        pushed = i.pushed_at.strftime("%Y-%m-%d %H:%M") if i.pushed_at else "-"
        table.add_row(i.module_type, i.repository, i.tag, short_digest(i.digest), pushed)
    return table


def configs_table(configs: Sequence[ConfigArtifact]) -> Table:
    """Table of config zips in S3."""
    table = Table(title="Configs (S3)", title_justify="left", header_style="bold")
    for col in ("DEVICE", "VERSION", "SIZE", "MODIFIED", "KEY"):
        table.add_column(col)
    for c in configs:
        modified = c.last_modified.strftime("%Y-%m-%d %H:%M") if c.last_modified else "-"
        table.add_row(c.module_name, c.version, _dash(c.size), modified, c.key)
    return table


def updates_table(updates: Sequence[Update]) -> Table:
    """Table of available updates (``fleetctl artifacts outdated``)."""
    table = Table(title="Updates available", title_justify="left", header_style="bold")
    for col in ("DEVICE", "TYPE", "ARTIFACT", "CURRENT", "LATEST"):
        table.add_column(col)
    for u in updates:
        table.add_row(
            u.device, u.module_type, u.kind, _dash(u.current), Text(u.latest, style="cyan")
        )
    return table


def plan_table(plan: DeployPlan) -> Table:
    """What a deployment will change, per device."""
    table = Table(
        title=f"Plan {plan.deployment_id} ({plan.kind}, cluster {plan.cluster})",
        title_justify="left",
        header_style="bold",
    )
    for col in ("DEVICE", "IMAGE", "CONFIG", "ACTION"):
        table.add_column(col)
    for item in plan.items:
        dep = item.device.deployed
        image = (
            f"{_dash(dep.image_tag)} → {item.image.tag}"
            if item.image_changes and item.image
            else _dash(dep.image_tag)
        )
        config = (
            f"{_dash(dep.config_version)} → {item.config.version}"
            if item.config_changes and item.config
            else _dash(dep.config_version)
        )
        action = Text("no-op", style="dim") if item.is_noop else Text("update", style="cyan")
        table.add_row(item.device.name, image, config, action)
    return table


def _outcome_rows(table: Table, outcomes: Sequence[DeviceOutcome]) -> None:
    for o in outcomes:
        state = o.state
        table.add_row(
            o.device.name,
            Text(o.status, style=_STATUS_STYLE.get(o.status, "")),
            _dash(state.image_tag if state else None),
            _dash(state.config_version if state else None),
            o.reason if o.status != "success" else "",
        )


def report_table(report: DeployReport) -> Table:
    """Per-device results of a deployment (including any rollback)."""
    table = Table(
        title=f"Result {report.plan.deployment_id}", title_justify="left", header_style="bold"
    )
    for col in ("DEVICE", "STATUS", "IMAGE", "CONFIG", "DETAIL"):
        table.add_column(col)
    _outcome_rows(table, report.outcomes)
    if report.rollback:
        table.add_section()
        table.add_row(Text("rollback", style="bold yellow"), "", "", "", "")
        _outcome_rows(table, report.rollback)
    return table


def validation_table(validation: ReleaseValidation) -> Table:
    """Checklist produced by ``fleetctl release validate``."""
    m = validation.manifest
    table = Table(
        title=f"Release {m.version} for {m.cluster}", title_justify="left", header_style="bold"
    )
    table.add_column("CHECK")
    table.add_column("RESULT")
    table.add_column("DETAIL")
    for c in validation.checks:
        table.add_row(
            c.name,
            Text("PASS", style="green") if c.ok else Text("FAIL", style="bold red"),
            c.detail,
        )
    return table


def history_table(entries: Sequence[HistoryEntry]) -> Table:
    """Deployment history (``fleetctl history``)."""
    table = Table(title="History", title_justify="left", header_style="bold")
    for col in ("TIME", "DEPLOYMENT", "DEVICE", "KIND", "STATUS", "IMAGE", "CONFIG", "OPERATOR"):
        table.add_column(col)
    for e in entries:
        image = f"{e.image_from or '-'} → {e.image_to}" if e.image_to else "-"
        config = f"{e.config_from or '-'} → {e.config_to}" if e.config_to else "-"
        table.add_row(
            e.timestamp,
            e.deployment_id,
            e.device,
            e.kind,
            Text(e.status, style=_STATUS_STYLE.get(e.status, "")),
            image,
            config,
            e.operator,
        )
    return table
