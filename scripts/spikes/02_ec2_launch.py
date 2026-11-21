"""Spike: launch a tagged instance with UserData and inspect it."""
import time
from _common import client

ec2 = client("ec2")
user_data = "#!/bin/sh\nmkdir -p /opt/module && echo spike-ok > /opt/module/userdata.txt\n"
r = ec2.run_instances(
    ImageId="ami-alpine", InstanceType="t3.micro", MinCount=1, MaxCount=1, UserData=user_data,
    TagSpecifications=[{"ResourceType": "instance", "Tags": [
        {"Key": "Name", "Value": "spike-arm1"}, {"Key": "ModuleType", "Value": "arm"}]}],
)
iid = r["Instances"][0]["InstanceId"]
print("launched", iid, r["Instances"][0]["State"])
for _ in range(30):
    inst = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
    if inst["State"]["Name"] == "running":
        break
    time.sleep(1)
print("state", inst["State"], "ip", inst.get("PrivateIpAddress"), "tags", inst.get("Tags"))
