"""boto3 client factory.

This is the only place that creates boto3 clients. Everything else receives clients as
arguments, which is what lets unit tests inject moto-backed clients.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ecr import ECRClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_ssm import SSMClient

    from fleetctl.settings import Settings

_BOTO_CONFIG = Config(
    retries={"max_attempts": 5, "mode": "standard"},
    s3={"addressing_style": "path"},  # required by Floci; harmless on AWS
    connect_timeout=5,
    read_timeout=30,
)


@dataclass(frozen=True)
class AwsClients:
    """The boto3 clients fleetctl uses.

    Attributes:
        ec2: Devices (instances) and their tags.
        ecr: Module service images.
        s3: Config zips (operator side).
        s3_device: S3 client whose endpoint is the one *devices* see. It is used only to
            presign URLs.
        ssm: Run Command, the channel used to deploy to devices.
        dynamodb: Deploy locks and history.
    """

    ec2: EC2Client
    ecr: ECRClient
    s3: S3Client
    s3_device: S3Client
    ssm: SSMClient
    dynamodb: DynamoDBClient

    @classmethod
    def from_settings(cls, settings: Settings) -> AwsClients:
        """Create every client, after checking that the endpoint is safe.

        Args:
            settings: Runtime settings.

        Returns:
            A fully populated :class:`AwsClients`.

        Raises:
            UnsafeEndpointError: Via :meth:`Settings.assert_safe`.
        """
        settings.assert_safe()
        session = boto3.session.Session(region_name=settings.region)
        url, cfg = settings.endpoint_url, _BOTO_CONFIG
        device_url = settings.device_endpoint_url or settings.endpoint_url
        return cls(
            ec2=session.client("ec2", endpoint_url=url, config=cfg),
            ecr=session.client("ecr", endpoint_url=url, config=cfg),
            s3=session.client("s3", endpoint_url=url, config=cfg),
            s3_device=session.client("s3", endpoint_url=device_url, config=cfg),
            ssm=session.client("ssm", endpoint_url=url, config=cfg),
            dynamodb=session.client("dynamodb", endpoint_url=url, config=cfg),
        )
