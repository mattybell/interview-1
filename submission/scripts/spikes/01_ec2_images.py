"""Spike: what AMIs does Floci expose, and what does RunInstances give back?"""
from _common import client

ec2 = client("ec2")
imgs = ec2.describe_images()["Images"]
print(f"{len(imgs)} images")
for i in imgs[:15]:
    print(i.get("ImageId"), "|", i.get("Name"), "|", i.get("Description", "")[:80])
