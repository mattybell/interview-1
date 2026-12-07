"""Spike: ECR repo + auth token shape; S3 versioned put + presigned URL usable from a device."""
import base64
import boto3
from _common import client, KW

ecr = client("ecr")
try:
    repo = ecr.create_repository(repositoryName="spike-arm",
                                 imageTagMutability="IMMUTABLE",
                                 imageScanningConfiguration={"scanOnPush": True})["repository"]
except ecr.exceptions.RepositoryAlreadyExistsException:
    repo = ecr.describe_repositories(repositoryNames=["spike-arm"])["repositories"][0]
print("repo uri", repo["repositoryUri"], "mutability", repo.get("imageTagMutability"))
auth = ecr.get_authorization_token()["authorizationData"][0]
user, pw = base64.b64decode(auth["authorizationToken"]).decode().split(":", 1)
print("proxy", auth["proxyEndpoint"], "user", user, "pwlen", len(pw))

s3 = client("s3")
b = "spike-bucket"
try:
    s3.create_bucket(Bucket=b)
except Exception as e:  # noqa: BLE001
    print("bucket:", e)
s3.put_bucket_versioning(Bucket=b, VersioningConfiguration={"Status": "Enabled"})
r = s3.put_object(Bucket=b, Key="configs/x.zip", Body=b"hello", Metadata={"sha256": "abc"})
print("version id", r.get("VersionId"))
h = s3.head_object(Bucket=b, Key="configs/x.zip")
print("metadata", h["Metadata"])
dev = boto3.client("s3", **{**KW, "endpoint_url": "http://floci:4566"},
                   config=boto3.session.Config(s3={"addressing_style": "path"}))
print("PRESIGNED", dev.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "configs/x.zip"}, ExpiresIn=300))
