"""Spike: can SSM Run Command execute in an instance, and what can the instance reach?"""
import sys
import time
from _common import client

iid = sys.argv[1]
ssm = client("ssm")
script = r"""
set -e
echo "whoami=$(whoami) host=$(hostname)"
cat /etc/resolv.conf | head -3
getent hosts floci || echo "no dns for floci"
getent hosts localhost.floci.io || echo "no dns for localhost.floci.io"
curl -s -m 3 -o /dev/null -w "floci-by-name:%{http_code}\n" http://floci:4566/_floci/health || echo "floci-by-name: fail"
curl -s -m 3 -o /dev/null -w "floci-dns:%{http_code}\n" http://localhost.floci.io:4566/_floci/health || echo "floci-dns: fail"
curl -s -m 3 http://169.254.169.254/latest/meta-data/instance-id; echo
curl -s -m 3 http://169.254.169.254/latest/meta-data/iam/security-credentials/; echo
echo "stderr-line" 1>&2
"""
cmd = ssm.send_command(InstanceIds=[iid], DocumentName="AWS-RunShellScript",
                       Parameters={"commands": [script]}, TimeoutSeconds=60)["Command"]
cid = cmd["CommandId"]
print("command", cid, cmd["Status"])
for _ in range(60):
    time.sleep(1)
    try:
        inv = ssm.get_command_invocation(CommandId=cid, InstanceId=iid)
    except Exception as exc:  # noqa: BLE001
        print("not yet:", type(exc).__name__, exc)
        continue
    if inv["Status"] not in ("Pending", "InProgress", "Delayed"):
        break
print("status", inv["Status"], "rc", inv.get("ResponseCode"))
print("--stdout--\n" + inv.get("StandardOutputContent", ""))
print("--stderr--\n" + inv.get("StandardErrorContent", ""))
