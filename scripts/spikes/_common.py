"""Shared boto3 setup for throwaway Floci spikes."""
import boto3

ENDPOINT = "http://localhost:4566"
KW = dict(endpoint_url=ENDPOINT, region_name="us-east-1",
          aws_access_key_id="test", aws_secret_access_key="test")


def client(name: str):
    return boto3.client(name, **KW)
