"""Deploy locks and audit history in DynamoDB (single-table design).

================  ========================  =====================================
Item              pk                        sk
================  ========================  =====================================
Per-device lock   ``LOCK#<instance-id>``    ``LOCK``
History entry     ``CLUSTER#<cluster>``     ``<iso-ts>#<deploy-id>#<device>``
================  ========================  =====================================

There is one history entry per device per deployment.

Locks carry an ``expires_at`` epoch so a crashed operator's lock can be taken over after it expires
(the same attribute is the table's TTL, so DynamoDB also garbage-collects them).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from botocore.exceptions import ClientError

from fleetctl.errors import LockError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import AttributeValueTypeDef


@dataclass(frozen=True)
class HistoryEntry:
    """One device's part in one deployment."""

    timestamp: str
    deployment_id: str
    cluster: str
    device: str
    kind: str
    status: str
    reason: str
    operator: str
    image_from: str = ""
    image_to: str = ""
    config_from: str = ""
    config_to: str = ""
    release: str = ""


def _s(value: str) -> AttributeValueTypeDef:
    return {"S": value}


class Ledger:
    """Locks and history for deployments.

    Args:
        dynamodb: DynamoDB client.
        table: Table name (``pk``/``sk`` string keys, TTL on ``expires_at``).
        clock: Returns the current epoch seconds (injected in tests).
    """

    def __init__(
        self, dynamodb: DynamoDBClient, table: str, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._db = dynamodb
        self._table = table
        self._clock = clock

    # ------------------------------------------------------------------ locks
    def acquire(
        self, instance_id: str, *, deployment_id: str, operator: str, ttl_s: int = 900
    ) -> None:
        """Take the deploy lock for a device.

        The conditional write is atomic, so two operators can never deploy to the same device at
        the same time. An expired lock (``expires_at`` in the past) may be taken over.

        Raises:
            LockError: If someone else holds a live lock.
        """
        now = int(self._clock())
        try:
            self._db.put_item(
                TableName=self._table,
                Item={
                    "pk": _s(f"LOCK#{instance_id}"),
                    "sk": _s("LOCK"),
                    "deployment_id": _s(deployment_id),
                    "operator": _s(operator),
                    "acquired_at": {"N": str(now)},
                    "expires_at": {"N": str(now + ttl_s)},
                },
                ConditionExpression="attribute_not_exists(pk) OR expires_at < :now",
                ExpressionAttributeValues={":now": {"N": str(now)}},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            holder = self.lock_holder(instance_id)
            raise LockError(
                f"{instance_id} is locked by {holder or 'another deployment'}; "
                "wait for it to finish (locks expire automatically)"
            ) from exc

    def release(self, instance_id: str, *, deployment_id: str) -> None:
        """Release a lock, but only if this deployment still owns it."""
        try:
            self._db.delete_item(
                TableName=self._table,
                Key={"pk": _s(f"LOCK#{instance_id}"), "sk": _s("LOCK")},
                ConditionExpression="deployment_id = :d",
                ExpressionAttributeValues={":d": _s(deployment_id)},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    def lock_holder(self, instance_id: str) -> str | None:
        """Describe who holds a device's lock, e.g. ``dep-123 (alice)``, or None."""
        item = self._db.get_item(
            TableName=self._table,
            Key={"pk": _s(f"LOCK#{instance_id}"), "sk": _s("LOCK")},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return None
        return f"{item['deployment_id']['S']} ({item['operator']['S']})"

    # ------------------------------------------------------------------ history
    def record(self, entry: HistoryEntry) -> None:
        """Append one history entry."""
        item: dict[str, AttributeValueTypeDef] = {
            "pk": _s(f"CLUSTER#{entry.cluster}"),
            "sk": _s(f"{entry.timestamp}#{entry.deployment_id}#{entry.device}"),
        }
        for key, value in asdict(entry).items():
            if value:
                item[key] = _s(str(value))
        self._db.put_item(TableName=self._table, Item=item)

    def history(
        self, cluster: str, *, device: str | None = None, limit: int = 20
    ) -> list[HistoryEntry]:
        """Most recent history entries for a cluster, newest first.

        Args:
            cluster: Cluster id.
            device: Only entries for this device.
            limit: Maximum number of entries returned.
        """
        known = {f.name for f in fields(HistoryEntry)}
        entries: list[HistoryEntry] = []
        pages = self._db.get_paginator("query").paginate(
            TableName=self._table,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": _s(f"CLUSTER#{cluster}")},
            ScanIndexForward=False,
        )
        for page in pages:
            for item in page.get("Items", []):
                values = {k: str(v.get("S", "")) for k, v in item.items() if k in known}
                entry = HistoryEntry(**values)
                if device is None or entry.device == device:
                    entries.append(entry)
                if len(entries) >= limit:
                    return entries
        return entries


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string with milliseconds (sortable)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
